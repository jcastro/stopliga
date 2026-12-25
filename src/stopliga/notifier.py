"""Notification delivery helpers."""

from __future__ import annotations

import http.client
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlunparse

from .errors import NetworkError, NotificationDeliveryError, StopLigaError
from .logging_utils import log_event
from .models import Config, NotificationLanguage, SyncResult
from .state import utcnow_iso
from .utils import HTTP_TRANSPORT_ERRORS, compact_json_bytes, make_ssl_context, read_limited, sleep_with_backoff

DEFAULT_USER_AGENT = "stopliga/0.1.37"


def _safe_notification_url(url: str, *, redact_path: bool = False) -> str:
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<invalid URL>"
    netloc = parsed.hostname or ""
    if ":" in netloc:
        netloc = f"[{netloc}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port:
        netloc = f"{netloc}:{port}"
    path = parsed.path
    if redact_path:
        # Webhook paths often embed the shared secret (for example Home Assistant webhook ids).
        return urlunparse((parsed.scheme, netloc, "/***" if path.strip("/") else path, "", "", ""))
    if parsed.hostname == "api.telegram.org" and "/bot" in path:
        prefix, _, suffix = path.partition("/bot")
        _, _, after_token = suffix.partition("/")
        path = f"{prefix}/bot***/{after_token}" if after_token else f"{prefix}/bot***"
    return urlunparse((parsed.scheme, netloc, path, "", "", ""))


@dataclass(frozen=True)
class ProviderRequestConfig:
    timeout: float
    retries: int
    verify_tls: bool
    ca_file: Any = None


@dataclass(frozen=True)
class NotificationState:
    delivered_providers: tuple[str, ...] = ()
    failures: dict[str, str] = field(default_factory=dict)
    gotify_message_id: int | None = None
    ntfy_message_id: str | None = None
    telegram_message_id: int | None = None
    telegram_chat_id: str | None = None

    @property
    def has_updates(self) -> bool:
        return (
            bool(self.delivered_providers)
            or self.gotify_message_id is not None
            or self.ntfy_message_id is not None
            or self.telegram_message_id is not None
            or self.telegram_chat_id is not None
        )


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float,
    retries: int,
    verify_tls: bool,
    ca_file,
    headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    body = compact_json_bytes(payload)
    safe_url = _safe_notification_url(url)
    try:
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=make_ssl_context(verify=verify_tls, ca_file=ca_file)),
            _RejectRedirectHandler(),
        )
    except (OSError, ValueError) as exc:
        raise NetworkError(f"Notification setup failed for {safe_url}: {_safe_transport_error(exc)}") from None
    logger = logging.getLogger("stopliga.notify")
    for attempt in range(1, max(1, retries) + 1):
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
                **(headers or {}),
            },
            method="POST",
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = read_limited(
                    response, max_bytes=1024 * 1024, content_length=response.headers.get("Content-Length")
                )
                if not raw:
                    return None
                try:
                    parsed = json.loads(raw.decode("utf-8", errors="replace"))
                except (ValueError, RecursionError):
                    return None
                return parsed if isinstance(parsed, dict) else None
        except ValueError as exc:
            raise NetworkError(f"Notification response exceeded its size limit for {safe_url}") from exc
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in {408, 429, 500, 502, 503, 504} and attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "notification_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    status=exc.code,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Notification request failed for {safe_url}: HTTP {exc.code}") from exc
        except HTTP_TRANSPORT_ERRORS as exc:
            if attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "notification_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    error=_safe_transport_error(exc),
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Notification request failed for {safe_url}: {_safe_transport_error(exc)}") from None
    return None


class _RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so only the configured endpoint can acknowledge a notification."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _safe_transport_error(exc: BaseException) -> str:
    """Describe a transport error without echoing text that may contain the webhook URL."""

    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException):
        return f"{type(exc).__name__} ({type(reason).__name__})"
    return type(exc).__name__


def _post_webhook(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float,
    retries: int,
    verify_tls: bool,
    ca_file,
    headers: dict[str, str] | None = None,
) -> None:
    """POST a webhook event, acknowledged only by a direct 2xx response."""

    safe_url = _safe_notification_url(url, redact_path=True)
    logger = logging.getLogger("stopliga.notify")
    try:
        urlparse(url).port  # noqa: B018 - raises ValueError on an invalid port
        body = compact_json_bytes(payload)
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=make_ssl_context(verify=verify_tls, ca_file=ca_file)),
            _RejectRedirectHandler(),
        )
    except (OSError, ValueError) as exc:
        raise NetworkError(f"Webhook setup failed for {safe_url}: {_safe_transport_error(exc)}") from None

    for attempt in range(1, max(1, retries) + 1):
        try:
            request = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": DEFAULT_USER_AGENT,
                    **(headers or {}),
                },
                method="POST",
            )
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            exc.close()
            if 300 <= exc.code < 400:
                raise NetworkError(f"Webhook request failed for {safe_url}: HTTP {exc.code} redirect refused") from None
            if exc.code in {408, 429, 500, 502, 503, 504} and attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "notification_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    status=exc.code,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Webhook request failed for {safe_url}: HTTP {exc.code}") from None
        except (ValueError, http.client.InvalidURL) as exc:
            # A malformed URL or header value can never succeed, and its message may echo the
            # URL or the bearer token, so fail without retrying and report only the error type.
            raise NetworkError(f"Webhook request failed for {safe_url}: {_safe_transport_error(exc)}") from None
        except HTTP_TRANSPORT_ERRORS as exc:
            error = _safe_transport_error(exc)
            if attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "notification_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    error=error,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Webhook request failed for {safe_url}: {error}") from None

        # The webhook contract has no response body: the status alone acknowledges delivery,
        # so the body is never read and a broken body cannot leave the event pending.
        status = getattr(response, "status", None)
        try:
            response.close()
        except HTTP_TRANSPORT_ERRORS:
            pass
        if not isinstance(status, int) or not 200 <= status < 300:
            raise NetworkError(f"Webhook request failed for {safe_url}: unexpected HTTP {status}")
        return
    raise NetworkError(f"Webhook request failed for {safe_url}")


def _gotify_request_config(config: Config) -> ProviderRequestConfig:
    return ProviderRequestConfig(
        timeout=config.notification_timeout,
        retries=config.notification_retries,
        verify_tls=config.gotify_verify_tls if config.gotify_verify_tls is not None else config.notification_verify_tls,
        ca_file=config.gotify_ca_file or config.notification_ca_file,
    )


def _ntfy_request_config(config: Config) -> ProviderRequestConfig:
    return ProviderRequestConfig(
        timeout=config.notification_timeout,
        retries=config.notification_retries,
        verify_tls=config.ntfy_verify_tls if config.ntfy_verify_tls is not None else config.notification_verify_tls,
        ca_file=config.ntfy_ca_file or config.notification_ca_file,
    )


def _telegram_request_config(config: Config) -> ProviderRequestConfig:
    return ProviderRequestConfig(
        timeout=config.notification_timeout,
        retries=config.notification_retries,
        verify_tls=config.telegram_verify_tls
        if config.telegram_verify_tls is not None
        else config.notification_verify_tls,
        ca_file=config.telegram_ca_file or config.notification_ca_file,
    )


def _webhook_request_config(config: Config) -> ProviderRequestConfig:
    return ProviderRequestConfig(
        timeout=config.notification_timeout,
        retries=config.notification_retries,
        verify_tls=config.webhook_verify_tls
        if config.webhook_verify_tls is not None
        else config.notification_verify_tls,
        ca_file=config.webhook_ca_file or config.notification_ca_file,
    )


def _blocked_label(is_blocked: bool, language: NotificationLanguage) -> str:
    if language == "es":
        return "ACTIVO" if is_blocked else "INACTIVO"
    return "ACTIVE" if is_blocked else "INACTIVE"


def _configured_notification_providers(config: Config) -> list[str]:
    providers: list[str] = []
    if config.gotify_url and config.gotify_token:
        providers.append("Gotify")
    if config.ntfy_url and config.ntfy_topic:
        providers.append("ntfy")
    if config.telegram_bot_token and config.resolved_telegram_chat_id():
        providers.append("Telegram")
    if config.webhook_url:
        providers.append("Webhook")
    return providers


def _destination_scope_label(config: Config) -> str:
    if config.hayahora_isp:
        return f"ISP: {config.hayahora_isp} / last {config.hayahora_lookback_hours}h"
    return f"ISP: all active ISPs / last {config.hayahora_lookback_hours}h"


def _display_scope(config: Config) -> str:
    # The webhook's destination_scope field is part of the existing API.
    if config.language == "en":
        return _destination_scope_label(config)
    hours = config.hayahora_lookback_hours
    period = "última hora" if hours == 1 else f"últimas {hours} horas"
    operators = config.hayahora_isp or "todos los operadores activos"
    return f"{operators} · {period}"


def build_startup_notification_message(config: Config) -> str | None:
    providers = _configured_notification_providers(config)
    if not providers:
        return None

    if config.language == "es":
        controller = {"unifi": "UniFi", "omada": "Omada", "opnsense": "OPNsense"}[config.router_type]
        mode = "continuo" if config.run_mode == "loop" else "una sola ejecución"
        return "\n".join(
            [
                "🛡️ StopLiga",
                "✅ StopLiga arrancado",
                "",
                "El servicio se ha iniciado correctamente.",
                f"- Ruta: {config.route_name}",
                f"- Controlador: {controller}",
                f"- Modo: {mode}",
                f"- Alcance: {_display_scope(config)}",
                f"- Canales: {', '.join(providers)}",
                "",
                "Si recibes este mensaje, las notificaciones funcionan.",
            ]
        )

    return "\n".join(
        [
            "🛡️ StopLiga",
            "✅ Startup notification test",
            "",
            "The service has started successfully.",
            f"- Route: {config.route_name}",
            f"- Backend: {config.router_type}",
            f"- Mode: {config.run_mode}",
            f"- Destination scope: {_destination_scope_label(config)}",
            f"- Providers: {', '.join(providers)}",
            "",
            "If you received this message, notification delivery is working.",
        ]
    )


def build_notification_message(
    config: Config,
    result: SyncResult,
    previous_state: dict[str, object],
    *,
    include_block_status: bool = True,
    include_destinations: bool = True,
) -> str | None:
    changes: list[str] = []
    spanish = config.language == "es"
    status = _blocked_label(result.is_blocked, config.language)
    previous_blocked = previous_state.get("last_is_blocked")
    if include_block_status and (not isinstance(previous_blocked, bool) or previous_blocked != result.is_blocked):
        transition = status
        if isinstance(previous_blocked, bool):
            transition = f"{_blocked_label(previous_blocked, config.language)} -> {status}"
        status_label = "Estado del bloqueo" if spanish else "Block status"
        changes.append(f"- 🚦 {status_label}: {transition}")

    if include_destinations and (result.added_destinations or result.removed_destinations):
        parts: list[str] = []
        if added := result.added_destinations:
            label = ("añadido" if added == 1 else "añadidos") if spanish else "added"
            parts.append(f"+{added} {label}")
        if removed := result.removed_destinations:
            label = ("eliminado" if removed == 1 else "eliminados") if spanish else "removed"
            parts.append(f"-{removed} {label}")
        destinations = "Destinos" if spanish else "Destinations"
        changes.append(f"- 🌐 {destinations}: {', '.join(parts)}")

    if not changes:
        return None

    indicator = "🔴" if result.is_blocked else "🟢"
    return "\n".join(
        [
            "🛡️ StopLiga",
            f"📍 {'Ruta' if spanish else 'Route'}: {result.route_name}",
            "",
            "Cambios detectados:" if spanish else "Changes detected:",
            *changes,
            "",
            "Estado actual:" if spanish else "Current state:",
            f"- {indicator} {'Bloqueo' if spanish else 'Blocking'}: {status}",
            f"- 🎯 {'Alcance' if spanish else 'Destination scope'}: {_display_scope(config)}",
            f"- 📦 {'Destinos previstos' if spanish else 'Desired destinations'}: {result.desired_destinations}",
        ]
    )


def _extract_gotify_message_id(response: dict[str, Any] | None) -> int | None:
    if response is None:
        return None
    value = response.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _extract_ntfy_message_id(response: dict[str, Any] | None) -> str | None:
    if response is None:
        return None
    value = response.get("id")
    return value if isinstance(value, str) and value.strip() else None


def _extract_telegram_message_id(response: dict[str, Any] | None) -> int | None:
    if response is None:
        return None
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    value = result.get("message_id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _webhook_payload(title: str, message: str, event: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "source": "stopliga",
        **(event or {}),
        "title": title,
        "message": message,
        "timestamp": utcnow_iso(),
    }


def _send_notification_message(
    config: Config,
    *,
    title: str,
    message: str,
    providers: set[str] | None = None,
    raise_on_failure: bool = True,
    event: dict[str, Any] | None = None,
) -> NotificationState:
    if not config.has_notifications():
        return NotificationState()

    logger = logging.getLogger("stopliga.notify")
    failures: dict[str, str] = {}
    delivered: list[str] = []
    gotify_message_id: int | None = None
    ntfy_message_id: str | None = None
    telegram_message_id: int | None = None
    telegram_chat_id: str | None = None

    if config.gotify_url and config.gotify_token and (providers is None or "gotify" in providers):
        try:
            gotify_url = config.gotify_url.rstrip("/") + "/message"
            request_config = _gotify_request_config(config)
            response = _post_json(
                gotify_url,
                {
                    "title": title,
                    "message": message,
                    "priority": config.gotify_priority,
                    "extras": {"client::display": {"contentType": "text/plain"}},
                },
                timeout=request_config.timeout,
                retries=request_config.retries,
                verify_tls=request_config.verify_tls,
                ca_file=request_config.ca_file,
                headers={"X-Gotify-Key": config.gotify_token},
            )
            delivered.append("gotify")
            gotify_message_id = _extract_gotify_message_id(response)
            log_event(logger, logging.INFO, "notification_sent", provider="gotify")
        except StopLigaError as exc:
            failures["gotify"] = str(exc)
            log_event(logger, logging.ERROR, "notification_provider_failed", provider="gotify", error=exc)

    if config.ntfy_url and config.ntfy_topic and (providers is None or "ntfy" in providers):
        try:
            request_config = _ntfy_request_config(config)
            headers = {"Authorization": f"Bearer {config.ntfy_token}"} if config.ntfy_token else None
            response = _post_json(
                config.ntfy_url.rstrip("/"),
                {
                    "topic": config.ntfy_topic,
                    "title": title,
                    "message": message,
                    "priority": config.ntfy_priority,
                    "tags": ["shield"],
                },
                timeout=request_config.timeout,
                retries=request_config.retries,
                verify_tls=request_config.verify_tls,
                ca_file=request_config.ca_file,
                headers=headers,
            )
            delivered.append("ntfy")
            ntfy_message_id = _extract_ntfy_message_id(response)
            log_event(logger, logging.INFO, "notification_sent", provider="ntfy")
        except StopLigaError as exc:
            failures["ntfy"] = str(exc)
            log_event(logger, logging.ERROR, "notification_provider_failed", provider="ntfy", error=exc)

    telegram_target = config.resolved_telegram_chat_id()
    if config.telegram_bot_token and telegram_target and (providers is None or "telegram" in providers):
        try:
            telegram_url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
            request_config = _telegram_request_config(config)
            telegram_payload = {
                "chat_id": telegram_target,
                "text": message,
                "disable_web_page_preview": True,
            }
            if config.telegram_topic_id is not None:
                telegram_payload["message_thread_id"] = config.telegram_topic_id
            response = _post_json(
                telegram_url,
                telegram_payload,
                timeout=request_config.timeout,
                retries=request_config.retries,
                verify_tls=request_config.verify_tls,
                ca_file=request_config.ca_file,
            )
            if not response or response.get("ok") is not True:
                raise NetworkError("Telegram did not confirm message delivery")
            delivered.append("telegram")
            telegram_message_id = _extract_telegram_message_id(response)
            telegram_chat_id = telegram_target if telegram_message_id is not None else None
            log_event(logger, logging.INFO, "notification_sent", provider="telegram")
        except StopLigaError as exc:
            failures["telegram"] = str(exc)
            log_event(logger, logging.ERROR, "notification_provider_failed", provider="telegram", error=exc)

    if config.webhook_url and (providers is None or "webhook" in providers):
        try:
            request_config = _webhook_request_config(config)
            headers = {"Authorization": f"Bearer {config.webhook_token}"} if config.webhook_token else None
            _post_webhook(
                config.webhook_url,
                _webhook_payload(title, message, event),
                timeout=request_config.timeout,
                retries=request_config.retries,
                verify_tls=request_config.verify_tls,
                ca_file=request_config.ca_file,
                headers=headers,
            )
            delivered.append("webhook")
            log_event(logger, logging.INFO, "notification_sent", provider="webhook")
        except StopLigaError as exc:
            failures["webhook"] = str(exc)
            log_event(logger, logging.ERROR, "notification_provider_failed", provider="webhook", error=exc)

    if failures and raise_on_failure:
        raise NotificationDeliveryError(failures)
    return NotificationState(
        delivered_providers=tuple(delivered),
        failures=failures,
        gotify_message_id=gotify_message_id,
        ntfy_message_id=ntfy_message_id,
        telegram_message_id=telegram_message_id,
        telegram_chat_id=telegram_chat_id,
    )


def send_startup_notification(config: Config) -> None:
    if config.dry_run or not config.has_notifications():
        return

    message = build_startup_notification_message(config)
    if not message:
        return

    _send_notification_message(
        config,
        title="StopLiga arrancado" if config.language == "es" else "StopLiga Startup",
        message=message,
        event={
            "event": "startup",
            "route": config.route_name,
            "router": config.router_type,
            "mode": config.run_mode,
        },
    )


def notification_targets(config: Config, result: SyncResult, previous_state: dict[str, object]) -> set[str]:
    if result.dry_run:
        return set()
    pending = previous_state.get("notification_pending", {})
    acknowledged = previous_state.get("last_notified_blocked", {})
    pending = pending if isinstance(pending, dict) else {}
    acknowledged = acknowledged if isinstance(acknowledged, dict) else {}
    targets = set()
    for provider in _configured_notification_providers(config):
        provider = provider.lower()
        confirmed = acknowledged.get(provider)
        before = confirmed if isinstance(confirmed, bool) else previous_state.get("last_is_blocked")
        if (isinstance(before, bool) and before != result.is_blocked) or (
            provider in pending and confirmed != result.is_blocked
        ):
            targets.add(provider)
    return targets


def send_notifications(config: Config, result: SyncResult, previous_state: dict[str, object]) -> NotificationState:
    targets = notification_targets(config, result, previous_state)
    if not targets:
        return NotificationState()
    message_previous = dict(previous_state)
    # Retrying an undelivered transition must not depend on last observed feed state.
    message_previous["last_is_blocked"] = not result.is_blocked
    message = build_notification_message(
        config, result, message_previous, include_block_status=True, include_destinations=False
    )
    if not message:
        return NotificationState()
    return _send_notification_message(
        config,
        title="StopLiga",
        message=message,
        providers=targets,
        raise_on_failure=False,
        event={
            "event": "block_status_changed",
            "route": result.route_name,
            "router": config.router_type,
            "is_blocked": result.is_blocked,
            "route_enabled": result.desired_enabled,
            "desired_destinations": result.desired_destinations,
            "destination_scope": _destination_scope_label(config),
        },
    )
