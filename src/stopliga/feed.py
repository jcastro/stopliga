"""Feed download, validation and normalization."""

from __future__ import annotations

import heapq
import gzip
import io
import ijson  # type: ignore[import-untyped]
import json
import logging
import re
import socket
import zlib
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from math import ceil
from typing import Any, Literal, overload
from urllib.parse import urlparse, urlunparse

from .errors import ConfigError, InvalidFeedError, NetworkError, StaleFeedError
from .feed_policy import validate_feed_redirect_url
from .logging_utils import log_event
from .models import Config, FeedSnapshot
from .utils import (
    HTTP_TRANSPORT_ERRORS,
    canonicalize_ip_token,
    canonicalize_ip_token_with_key,
    ip_token_sort_key,
    IpTokenSortKey,
    make_ssl_context,
    LimitedReader,
    safe_transport_error,
    sleep_with_backoff,
    stable_hash,
    sort_ip_tokens,
)

DEFAULT_USER_AGENT = "stopliga/0.1.38"
HAYAHORA_DNS_STATUS_HOST = "blocked.dns.hayahora.futbol"
HAYAHORA_STATUS_JSON_URL = "https://hayahora.futbol/estado/data.json"
# Hayahora's canonical JSON feed is historical and keeps growing over time,
# so keep a larger ceiling here than the generic response limit.
HAYAHORA_STATUS_MAX_BYTES = 16 * 1024 * 1024
# Global block detection uses the Hayahora thresholds and counts each
# normalized ISP at most once per IP, independently of destination filtering.
HAYAHORA_HERO_DESCRIPTION = "Cloudflare"
HAYAHORA_HERO_MIN_PROVIDER_MATCHES = 3
HAYAHORA_HERO_MIN_CONFIRMED_IPS = 11
HAYAHORA_HERO_SENTINEL_IPS = frozenset({"188.114.96.5", "188.114.97.5"})
_TRUE_STATES = frozenset({"true", "1", "yes", "on", "blocked", "active", "enabled"})
_FALSE_STATES = frozenset({"false", "0", "no", "off", "unblocked", "inactive", "disabled"})


@dataclass(slots=True)
class _ActiveIPs:
    """One timestamp per valid destination, even when many ISPs report it."""

    latest: dict[str, datetime] = field(default_factory=dict)
    invalid: list[tuple[str, datetime]] = field(default_factory=list)

    def add(self, ip: str, stamp: datetime, *, known_valid: bool) -> None:
        if not known_valid and ip not in self.latest:
            try:
                ip = canonicalize_ip_token(ip)
            except ValueError:
                # The cutoff and invalid-entry policy are applied after lastUpdate.
                # Preserve the order and multiplicity of invalid rows for reporting.
                self.invalid.append((ip, stamp))
                return
        previous = self.latest.get(ip)
        if previous is None or stamp > previous:
            self.latest[ip] = stamp

    def within_window(self, cutoff: datetime, policy: str, limit: int | None) -> tuple[list[str], list[str]]:
        # Keys are already canonical and unique. Filter before creating any
        # sort keys, and let list.sort release them as soon as it finishes.
        destinations = [ip for ip, stamp in self.latest.items() if stamp >= cutoff]
        if limit is not None and len(destinations) > limit:
            raise InvalidFeedError(f"Validated destination count exceeds configured safety ceiling {limit}")
        invalid = [ip for ip, stamp in self.invalid if stamp >= cutoff]
        if invalid and policy != "ignore":
            raise InvalidFeedError(f"Invalid IP/CIDR entry: {invalid[0]!r}")
        destinations.sort(key=ip_token_sort_key)
        return destinations, invalid


@dataclass(slots=True)
class _HistoryScan:
    payload: dict[str, Any]
    inspected_entries: int
    available_isps: dict[str, str]
    latest_state_at: datetime | None
    other_providers: dict[str, tuple[str, ...]]
    # During sync the full nested JSON rows are unnecessary. lastUpdate may
    # occur after data, so keep candidate addresses and their parsed dates.
    candidates: _ActiveIPs | None = None


class FeedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_private_hosts: bool):
        self.allow_private_hosts = allow_private_hosts

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            validate_feed_redirect_url(
                newurl,
                source_url=req.full_url,
                allow_private_hosts=self.allow_private_hosts,
            )
        except ConfigError as exc:
            raise NetworkError(f"Unsafe feed redirect blocked: {exc}") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _truthy_state(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STATES:
            return True
        if normalized in _FALSE_STATES:
            return False
    raise InvalidFeedError(f"Unsupported status value: {value!r}")


def _sample_canonical_ip_tokens(values: Iterable[str], *, limit: int = 5) -> list[str]:
    # Callers already supply unique, validated IPs.
    return heapq.nsmallest(limit, values, key=ip_token_sort_key)


def parse_status_payload_value(
    payload: Any, *, other_providers: dict[str, tuple[str, ...]] | None = None
) -> tuple[dict[str, Any], bool]:
    """Parse a decoded status payload defensively."""

    if not isinstance(payload, dict):
        raise InvalidFeedError("Status feed root must be a JSON object")

    if "isBlocked" in payload:
        return payload, _truthy_state(payload["isBlocked"])
    if "blocked" in payload:
        return payload, _truthy_state(payload["blocked"])
    if "state" in payload:
        return payload, _truthy_state(payload["state"])
    hayahora_status = _parse_hayahora_status_payload(payload, other_providers)
    if hayahora_status is not None:
        return hayahora_status
    raise InvalidFeedError(
        "Status feed does not expose isBlocked, blocked, state or a supported hayahora history payload"
    )


def parse_status_payload(raw_text: str) -> tuple[dict[str, Any], bool]:
    """Parse the status JSON defensively."""

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise InvalidFeedError("Status feed is not valid JSON") from exc
    return parse_status_payload_value(payload)


def _record_active_provider(providers: dict[str, tuple[str, ...]], ip: str, isp: str | None) -> str | None:
    try:
        # Multiple ISPs commonly report the exact same canonical address.
        token = ip if ip in providers else canonicalize_ip_token(ip)
    except ValueError:
        return None
    # Keep even unlabelled IPs for the sentinel rule, but never count an
    # unknown provider as evidence for the multi-provider threshold.
    names = providers.setdefault(token, ())
    if isp and len(names) < HAYAHORA_HERO_MIN_PROVIDER_MATCHES and isp not in names:
        providers[token] = (*names, isp)
    return token


def _parse_hayahora_status_payload(
    payload: dict[str, Any], other_providers: dict[str, tuple[str, ...]] | None = None
) -> tuple[dict[str, Any], bool] | None:
    data = payload.get("data")
    if not isinstance(data, list):
        return None

    # The scan owns this accumulator. Adding the selected rows is idempotent.
    providers: dict[str, tuple[str, ...]] = other_providers if other_providers is not None else {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        ip_value = entry.get("ip")
        if not isinstance(ip_value, str) or not ip_value.strip():
            continue
        description = entry.get("description")
        if description != HAYAHORA_HERO_DESCRIPTION:
            continue
        state_changes = entry.get("stateChanges")
        if not isinstance(state_changes, list) or not state_changes:
            continue

        latest_state: bool | None = None
        for change in reversed(state_changes):
            if not isinstance(change, dict) or "state" not in change:
                continue
            latest_state = _truthy_state(change["state"])
            break
        if latest_state:
            _record_active_provider(providers, ip_value, normalize_hayahora_isp(entry.get("isp")))

    active_ip_count = len(providers)
    sentinel_hits = HAYAHORA_HERO_SENTINEL_IPS.intersection(providers)
    confirmed_ips = [ip for ip, names in providers.items() if len(names) >= HAYAHORA_HERO_MIN_PROVIDER_MATCHES]
    confirmed_ip_count = len(confirmed_ips)
    sentinel_pair_blocked = HAYAHORA_HERO_SENTINEL_IPS.issubset(sentinel_hits)
    is_blocked = confirmed_ip_count >= HAYAHORA_HERO_MIN_CONFIRMED_IPS or sentinel_pair_blocked
    summarized_payload: dict[str, Any] = {
        "source": "hayahora-history-json",
        "lastUpdate": payload.get("lastUpdate"),
        "blocked": is_blocked,
        "activeIpCount": active_ip_count,
        "confirmedIpCount": confirmed_ip_count,
        "strategy": "hayahora-site-hero",
        "providerMatchThreshold": HAYAHORA_HERO_MIN_PROVIDER_MATCHES,
        "minConfirmedIpCount": HAYAHORA_HERO_MIN_CONFIRMED_IPS,
        "sentinelPairBlocked": sentinel_pair_blocked,
        "sentinelPair": sorted(HAYAHORA_HERO_SENTINEL_IPS),
    }
    if active_ip_count:
        summarized_payload["activeIpSample"] = _sample_canonical_ip_tokens(providers.keys())
    if confirmed_ip_count:
        summarized_payload["confirmedIpSample"] = (
            list(summarized_payload["activeIpSample"])
            if confirmed_ip_count == active_ip_count
            else _sample_canonical_ip_tokens(confirmed_ips)
        )
    if sentinel_hits:
        summarized_payload["sentinelPairHitSample"] = sorted(sentinel_hits, key=ip_token_sort_key)
    return summarized_payload, is_blocked


def normalize_hayahora_isp(value: Any) -> str | None:
    """Normalize Hayahora ISP labels for forgiving user configuration."""

    if not isinstance(value, str):
        return None
    normalized = " ".join(value.strip().casefold().split())
    return normalized or None


def _parse_hayahora_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if "T" not in raw and " " not in raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _hayahora_reference_time(payload: dict[str, Any]) -> datetime:
    parsed = _parse_hayahora_timestamp(payload.get("lastUpdate"))
    if parsed is not None:
        return parsed

    latest: datetime | None = None
    data = payload.get("data")
    if isinstance(data, list):
        for entry in data:
            if not isinstance(entry, dict):
                continue
            changes = entry.get("stateChanges")
            if not isinstance(changes, list):
                continue
            for change in changes:
                if not isinstance(change, dict):
                    continue
                timestamp = _parse_hayahora_timestamp(change.get("timestamp"))
                if timestamp is not None and (latest is None or timestamp > latest):
                    latest = timestamp
    return latest or datetime.now(timezone.utc)


def _history_candidates(
    data: list[Any], target_isp: str | None, available_isps: dict[str, str]
) -> Iterable[tuple[str, datetime]]:
    """Also support callers that supply a decoded or compacted history."""
    for entry in data:
        if not isinstance(entry, dict):
            continue
        if target_isp is not None:
            provider = normalize_hayahora_isp(entry.get("isp"))
            if provider is not None:
                available_isps.setdefault(provider, str(entry["isp"]).strip())
            if provider != target_isp:
                continue
        changes = entry.get("stateChanges")
        if not isinstance(changes, list) or not changes:
            continue
        latest = changes[-1]
        if not isinstance(latest, dict) or "state" not in latest or not _truthy_state(latest["state"]):
            continue
        stamp = _parse_hayahora_timestamp(latest.get("timestamp"))
        ip = entry.get("ip")
        if stamp is not None and isinstance(ip, str) and ip.strip():
            yield ip, stamp


def extract_hayahora_active_ips(
    payload: dict[str, Any] | _HistoryScan,
    *,
    isp: str | None = None,
    lookback_hours: int = 24,
    invalid_entry_policy: str = "fail",
    max_destinations: int | None = None,
) -> tuple[list[str], int, list[str]]:
    """Extract currently active Hayahora destinations, optionally filtered by ISP."""

    scan = None
    if isinstance(payload, _HistoryScan):
        scan = payload
        payload = scan.payload
    data = payload.get("data")
    if not isinstance(data, list):
        raise InvalidFeedError("Hayahora active destination mode requires a status payload with a data list")
    if lookback_hours < 1:
        raise InvalidFeedError("Hayahora lookback window must be >= 1 hour")

    target_isp = normalize_hayahora_isp(isp)
    try:
        cutoff = _hayahora_reference_time(payload) - timedelta(hours=lookback_hours)
    except OverflowError as exc:
        raise InvalidFeedError("Hayahora lookback window exceeds the supported date range") from exc
    available_isps = scan.available_isps if scan is not None else {}
    inspected = scan.inspected_entries if scan is not None else sum(isinstance(row, dict) for row in data)
    if scan is not None and scan.candidates is not None:
        destinations, invalid = scan.candidates.within_window(cutoff, invalid_entry_policy, max_destinations)
    else:
        valid: dict[str, IpTokenSortKey] = {}
        invalid = []
        for ip_value, latest_timestamp in _history_candidates(data, target_isp, available_isps):
            if latest_timestamp < cutoff or ip_value in valid:
                continue
            try:
                token, key = canonicalize_ip_token_with_key(ip_value)
                valid.setdefault(token, key)
            except ValueError:
                if invalid_entry_policy == "ignore":
                    invalid.append(ip_value)
                    continue
                raise InvalidFeedError(f"Invalid IP/CIDR entry: {ip_value!r}") from None
            if max_destinations is not None and len(valid) > max_destinations:
                raise InvalidFeedError(
                    f"Validated destination count exceeds configured safety ceiling {max_destinations}"
                )
        destinations = sorted(valid, key=valid.__getitem__)

    if target_isp is not None and target_isp not in available_isps:
        valid_options = ", ".join(sorted(available_isps.values(), key=str.casefold))
        raise InvalidFeedError(f"Unknown Hayahora ISP {isp!r}. Valid options: {valid_options}")

    return destinations, inspected, invalid


# Match the boundaries recognized by str.splitlines without materializing
# every line of a large TXT response before applying the destination limit.
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _iter_lines(text: str) -> Iterator[str]:
    start = 0
    for boundary in _LINE_BREAK.finditer(text):
        yield text[start : boundary.start()]
        start = boundary.end()
    if start < len(text):
        yield text[start:]


def parse_ip_list(
    raw_text: str, *, policy: str, max_destinations: int | None = None
) -> tuple[list[str], int, list[str]]:
    """Parse, validate and normalize a TXT IP list feed."""

    valid: dict[str, IpTokenSortKey] = {}
    invalid: list[str] = []
    raw_lines = 0

    for line in _iter_lines(raw_text):
        raw_lines += 1
        candidate = line.partition("#")[0].strip()
        if not candidate or candidate in valid:
            continue
        try:
            token, key = canonicalize_ip_token_with_key(candidate)
            valid.setdefault(token, key)
        except ValueError:
            if policy == "ignore":
                invalid.append(candidate)
                continue
            raise InvalidFeedError(f"Invalid IP/CIDR entry: {candidate!r}") from None
        if max_destinations is not None and len(valid) > max_destinations:
            raise InvalidFeedError(f"Validated destination count exceeds configured safety ceiling {max_destinations}")

    ordered = sorted(valid, key=valid.__getitem__)
    return ordered, raw_lines, invalid


@overload
def fetch_text(
    url: str,
    *,
    timeout: float,
    retries: int,
    verify_tls: bool,
    max_bytes: int,
    allow_private_hosts: bool = False,
    ca_file: Any = None,
    history_isp: str | None = None,
    history: Literal[True, "sync"],
) -> _HistoryScan: ...


@overload
def fetch_text(
    url: str,
    *,
    timeout: float,
    retries: int,
    verify_tls: bool,
    max_bytes: int,
    allow_private_hosts: bool = False,
    ca_file: Any = None,
    history_isp: str | None = None,
    history: Literal[False] = False,
) -> str: ...


def fetch_text(
    url: str,
    *,
    timeout: float,
    retries: int,
    verify_tls: bool,
    max_bytes: int,
    allow_private_hosts: bool = False,
    ca_file: Any = None,
    history_isp: str | None = None,
    history: bool | Literal["sync"] = False,
) -> str | _HistoryScan:
    """Fetch text or a compact status scan over HTTP(S)."""

    logger = logging.getLogger("stopliga.feed")
    try:
        context = make_ssl_context(verify=verify_tls, ca_file=ca_file)
    except (OSError, ValueError) as exc:
        raise NetworkError(f"Unable to initialize feed TLS ({type(exc).__name__})") from None
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        FeedRedirectHandler(allow_private_hosts=allow_private_hosts),
    )
    safe_url = _safe_log_url(url)

    for attempt in range(1, max(1, retries) + 1):
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json, text/plain;q=0.9, */*;q=0.1",
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with opener.open(request, timeout=timeout) as response, ExitStack() as stack:
                is_gzip = response.headers.get("Content-Encoding", "").strip().lower() == "gzip"
                try:
                    source = LimitedReader(response, max_bytes, response.headers.get("Content-Length"))
                    if is_gzip:
                        compressed = stack.enter_context(gzip.GzipFile(fileobj=source))
                        source = LimitedReader(compressed, max_bytes)
                    if history:
                        return _scan_history(source, isp=history_isp, for_sync=history == "sync")
                    body = source.readall()
                except ValueError as exc:
                    if is_gzip:
                        raise NetworkError(f"Invalid or oversized compressed feed from {safe_url}: {exc}") from exc
                    raise NetworkError(f"Unable to fetch {safe_url}: {exc}") from exc
                try:
                    return body.decode("utf-8")
                except UnicodeError as exc:
                    raise InvalidFeedError("Feed is not valid UTF-8") from exc
        except urllib.error.HTTPError as exc:
            exc.close()
            retryable_http = exc.code in {408, 429, 500, 502, 503, 504}
            if retryable_http and attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "feed_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    status=exc.code,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Unable to fetch {safe_url}: HTTP {exc.code}") from None
        except ValueError as exc:
            raise NetworkError(f"Invalid feed request for {safe_url}: {safe_transport_error(exc)}") from None
        except (*HTTP_TRANSPORT_ERRORS, EOFError, zlib.error) as exc:
            error = safe_transport_error(exc)
            if attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "feed_retry",
                    url=safe_url,
                    attempt=attempt,
                    retries=retries,
                    error=error,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Unable to fetch {safe_url}: {error}") from None
    raise NetworkError(f"Unable to fetch {safe_url}")


def _parse_dns_feed_host(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme != "dns":
        return None
    hostname = parsed.hostname
    if not hostname:
        raise InvalidFeedError("DNS feed URL must include a hostname")
    return hostname


def _is_dns_no_records_error(exc: socket.gaierror) -> bool:
    no_record_errnos = {
        getattr(socket, "EAI_NONAME", None),
        getattr(socket, "EAI_NODATA", None),
    }
    return exc.errno in {value for value in no_record_errnos if value is not None}


def _load_hayahora_canonical_status(config: Config) -> tuple[dict[str, Any], bool]:
    raw_status_text = fetch_text(
        HAYAHORA_STATUS_JSON_URL,
        timeout=config.request_timeout,
        retries=config.retries,
        verify_tls=config.feed_verify_tls,
        max_bytes=max(config.max_response_bytes, HAYAHORA_STATUS_MAX_BYTES),
        allow_private_hosts=config.feed_allow_private_hosts,
        ca_file=config.feed_ca_file,
    )
    return parse_status_payload(raw_status_text)


def _load_structured_hayahora_status(config: Config) -> _HistoryScan:
    status_url = config.status_url
    dns_host = _parse_dns_feed_host(status_url)
    if dns_host == HAYAHORA_DNS_STATUS_HOST:
        status_url = HAYAHORA_STATUS_JSON_URL

    raw_status_text = fetch_text(
        status_url,
        timeout=config.request_timeout,
        retries=config.retries,
        verify_tls=config.feed_verify_tls,
        max_bytes=max(config.max_response_bytes, HAYAHORA_STATUS_MAX_BYTES)
        if status_url == HAYAHORA_STATUS_JSON_URL
        else config.max_response_bytes,
        allow_private_hosts=config.feed_allow_private_hosts,
        ca_file=config.feed_ca_file,
        history="sync",
        history_isp=config.hayahora_isp,
    )
    scan = (
        raw_status_text
        if isinstance(raw_status_text, _HistoryScan)
        else _scan_history(raw_status_text, isp=config.hayahora_isp, for_sync=True)
    )
    if isinstance(scan.payload.get("data"), list):
        validate_feed_freshness(scan, config.feed_max_age_seconds)
    elif status_url == HAYAHORA_STATUS_JSON_URL:
        raise InvalidFeedError("Hayahora status payload must contain a data list")
    return scan


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def validate_feed_freshness(payload: dict[str, Any] | _HistoryScan, max_age_seconds: int) -> None:
    scan = None
    if isinstance(payload, _HistoryScan):
        scan = payload
        payload = scan.payload
    reference = _parse_hayahora_timestamp(payload.get("lastUpdate"))
    if reference is None:
        raise InvalidFeedError("Status feed requires a valid lastUpdate timestamp")
    age = (_utcnow() - reference).total_seconds()
    if age > max_age_seconds:
        raise StaleFeedError(
            f"Status feed is stale (lastUpdate={reference.isoformat()}, age={ceil(age)}s, limit={max_age_seconds}s). "
            "Preserving remote state"
        )
    if age < -300:
        raise InvalidFeedError(
            f"Status feed lastUpdate is in the future (lastUpdate={reference.isoformat()}, ahead={ceil(-age)}s). "
            "Preserving remote state"
        )
    latest_allowed = reference + timedelta(seconds=300)
    if scan is not None:
        if scan.latest_state_at is not None and scan.latest_state_at > latest_allowed:
            raise InvalidFeedError("Status feed contains a future state change")
        return
    for entry in payload.get("data", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("stateChanges", []):
            stamp = _parse_hayahora_timestamp(change.get("timestamp")) if isinstance(change, dict) else None
            if stamp is not None and stamp > latest_allowed:
                raise InvalidFeedError("Status feed contains a future state change")


def compact_history(raw_text: Any) -> dict[str, Any]:
    """Parse history and retain each entry's latest change."""
    return _scan_history(raw_text, keep_inactive=True).payload


def _scan_history(
    raw_text: Any, *, keep_inactive: bool = False, isp: str | None = None, for_sync: bool = False
) -> _HistoryScan:
    """Retain candidate destinations and the metadata needed to validate all rows."""
    source = io.BytesIO(raw_text.encode("utf-8")) if isinstance(raw_text, str) else raw_text
    entry_keys = {"data.item.ip": "ip", "data.item.isp": "isp", "data.item.description": "description"}
    change_keys = {"data.item.stateChanges.item.state": "state", "data.item.stateChanges.item.timestamp": "timestamp"}
    payload: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    candidates = _ActiveIPs() if for_sync else None
    # Repeated timestamps/ISP names are common. Drop both caches at the end of each scan.
    parse_stamp = lru_cache(maxsize=256)(_parse_hayahora_timestamp)
    normalize_isp = lru_cache(maxsize=64)(normalize_hayahora_isp)
    target_isp = normalize_hayahora_isp(isp)
    other_providers: dict[str, tuple[str, ...]] = {}
    entry: dict[str, Any] = {}
    change: dict[str, Any] = {}
    latest: dict[str, Any] | None = None
    latest_stamp: datetime | None = None
    data_seen = False
    changes_seen = False
    root_seen = False
    inspected_entries = 0
    available_isps: dict[str, str] = {}
    latest_state_at: datetime | None = None
    try:
        for prefix, event, value in ijson.parse(source):
            # Most events in a history are object keys. Only root keys
            # need work here. Nested fields are checked with their values.
            if event == "map_key":
                if not prefix and (value in payload or (value == "data" and data_seen)):
                    raise InvalidFeedError("Duplicate status feed keys are not supported")
                continue
            if prefix == "" and event == "start_map":
                if root_seen:
                    raise InvalidFeedError("Multiple status objects are not supported")
                root_seen = True
            elif prefix in {"lastUpdate", "isBlocked", "blocked", "state"}:
                if event not in {"string", "boolean", "null", "number"}:
                    raise InvalidFeedError("Invalid status feed metadata")
                payload[prefix] = value
            elif prefix == "data":
                if event == "start_array":
                    data_seen = True
                elif event != "end_array":
                    raise InvalidFeedError("Status feed data must be an array")
            elif prefix == "data.item" and event == "start_map":
                entry, latest, latest_stamp, changes_seen = {}, None, None, False
            elif prefix == "data.item" and event != "end_map":
                raise InvalidFeedError("Status feed data must contain objects")
            elif prefix in entry_keys:
                if event not in {"string", "null"}:
                    raise InvalidFeedError("Invalid status entry field")
                key = entry_keys[prefix]
                if key in entry:
                    raise InvalidFeedError("Duplicate status entry fields are not supported")
                entry[key] = value
            elif prefix == "data.item.stateChanges":
                if event == "start_array" and not changes_seen:
                    changes_seen = True
                elif event != "end_array":
                    raise InvalidFeedError("Status entry requires a single stateChanges array")
            elif prefix == "data.item.stateChanges.item" and event == "start_map":
                change = {}
            elif prefix == "data.item.stateChanges.item" and event != "end_map":
                raise InvalidFeedError("State changes must be objects")
            elif prefix in change_keys:
                if event not in {"string", "boolean", "null", "number"}:
                    raise InvalidFeedError("Invalid state change field")
                key = change_keys[prefix]
                if key in change:
                    raise InvalidFeedError("Duplicate state change fields are not supported")
                change[key] = value
            elif prefix == "data.item.stateChanges.item" and event == "end_map":
                stamp = parse_stamp(change.get("timestamp"))
                if for_sync and ("state" not in change or stamp is None):
                    raise InvalidFeedError("Each state change requires a state and a valid timestamp")
                if stamp is not None and (latest_state_at is None or stamp > latest_state_at):
                    latest_state_at = stamp
                if "state" in change and (
                    latest is None or (stamp is not None and (latest_stamp is None or stamp >= latest_stamp))
                ):
                    latest, latest_stamp = change, stamp
            elif prefix == "data.item" and event == "end_map":
                if for_sync and not changes_seen:
                    raise InvalidFeedError("Status entry is missing stateChanges")
                inspected_entries += 1
                if inspected_entries > 100_000:
                    raise InvalidFeedError("Status feed exceeds the 100000-entry safety ceiling")
                # A filtered scan must still recognize ISPs with no active rows.
                if for_sync and target_isp is None and (latest is None or latest["state"] is False):
                    continue
                provider = entry.get("isp")
                normalized = normalize_isp(provider)
                if normalized is not None and (target_isp is not None or not for_sync):
                    available_isps.setdefault(normalized, str(provider).strip())
                if not keep_inactive:
                    if latest is None or latest["state"] is False:
                        continue
                    state = latest["state"]
                    if isinstance(state, str):
                        state = state.strip().lower()
                        if state in _FALSE_STATES:
                            continue
                    selected = target_isp is None or normalized == target_isp
                    if not selected or candidates is not None:
                        hero = entry.get("description") == HAYAHORA_HERO_DESCRIPTION
                        if not selected and not hero:
                            continue
                        # Preserve invalid states in other providers for the normal
                        # validation path. An explicit global flag takes precedence.
                        if state is True or (isinstance(state, str) and state in _TRUE_STATES):
                            ip = entry.get("ip")
                            if for_sync and ip is None:
                                raise InvalidFeedError("Active status entry is missing its IP address")
                            if ip and ip.strip():
                                token = _record_active_provider(other_providers, ip, normalized) if hero else None
                                if selected and candidates is not None and latest_stamp is not None:
                                    candidates.add(token or ip, latest_stamp, known_valid=token is not None)
                            continue
                        if selected:
                            _truthy_state(state)
                entry["stateChanges"] = [latest] if latest is not None else []
                entries.append(entry)
    except (UnicodeError, ijson.JSONError, OverflowError, RecursionError) as exc:
        raise InvalidFeedError("Status feed is not valid JSON") from exc
    if not root_seen:
        raise InvalidFeedError("Status feed must be a JSON object")
    if data_seen:
        payload["data"] = entries
    return _HistoryScan(payload, inspected_entries, available_isps, latest_state_at, other_providers, candidates)


def _summarize_hayahora_active_status(
    payload: dict[str, Any],
    *,
    is_blocked: bool,
    active_ip_count: int,
    inspected_entries: int,
    strategy: str = "hayahora-active-destinations",
) -> dict[str, Any]:
    return {
        "source": "hayahora-history-json",
        "lastUpdate": payload.get("lastUpdate"),
        "blocked": is_blocked,
        "activeIpCount": active_ip_count,
        "inspectedEntryCount": inspected_entries,
        "strategy": strategy,
    }


def resolve_dns_addresses(hostname: str, *, retries: int) -> list[str]:
    """Resolve a DNS hostname into a deterministic list of IP addresses."""

    logger = logging.getLogger("stopliga.feed")
    last_error: Exception | None = None

    for attempt in range(1, max(1, retries) + 1):
        try:
            answers = socket.getaddrinfo(hostname, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
            resolved_values: list[str] = []
            for answer in answers:
                if len(answer) < 5 or not isinstance(answer[4], tuple) or not answer[4]:
                    continue
                candidate = answer[4][0]
                if isinstance(candidate, str) and candidate:
                    resolved_values.append(candidate)
            addresses = sort_ip_tokens(resolved_values)
            return [address for address in addresses if "/" not in address]
        except socket.gaierror as exc:
            if _is_dns_no_records_error(exc):
                log_event(logging.getLogger("stopliga.feed"), logging.DEBUG, "dns_no_records", url=f"dns://{hostname}")
                return []
            last_error = exc
            if attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "feed_retry",
                    url=f"dns://{hostname}",
                    attempt=attempt,
                    retries=retries,
                    error=exc,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Unable to resolve dns://{hostname}: {exc}") from exc
        except (OSError, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                log_event(
                    logger,
                    logging.WARNING,
                    "feed_retry",
                    url=f"dns://{hostname}",
                    attempt=attempt,
                    retries=retries,
                    error=exc,
                )
                sleep_with_backoff(attempt)
                continue
            raise NetworkError(f"Unable to resolve dns://{hostname}: {exc}") from exc
    raise NetworkError(f"Unable to resolve dns://{hostname}: {last_error}")


def load_status_snapshot(config: Config) -> tuple[dict[str, Any], bool]:
    if config.status_url == HAYAHORA_STATUS_JSON_URL:
        return _load_hayahora_canonical_status(config)

    dns_host = _parse_dns_feed_host(config.status_url)
    if dns_host is not None:
        if dns_host == HAYAHORA_DNS_STATUS_HOST:
            try:
                return _load_hayahora_canonical_status(config)
            except (InvalidFeedError, NetworkError) as exc:
                log_event(
                    logging.getLogger("stopliga.feed"),
                    logging.WARNING,
                    "feed_canonical_status_fallback",
                    dns_host=dns_host,
                    canonical_url=HAYAHORA_STATUS_JSON_URL,
                    error=exc,
                )
        resolved_ips = resolve_dns_addresses(dns_host, retries=config.retries)
        is_blocked = bool(resolved_ips)
        return {
            "source": "dns",
            "hostname": dns_host,
            "blocked": is_blocked,
            "recordCount": len(resolved_ips),
            "recordSample": resolved_ips[:5],
        }, is_blocked

    raw_status_text = fetch_text(
        config.status_url,
        timeout=config.request_timeout,
        retries=config.retries,
        verify_tls=config.feed_verify_tls,
        max_bytes=config.max_response_bytes,
        allow_private_hosts=config.feed_allow_private_hosts,
        ca_file=config.feed_ca_file,
    )
    return parse_status_payload(raw_status_text)


def _safe_log_url(url: str) -> str:
    parsed = urlparse(url)
    redacted_netloc = parsed.hostname or ""
    if ":" in redacted_netloc:
        redacted_netloc = f"[{redacted_netloc}]"
    if parsed.port:
        redacted_netloc = f"{redacted_netloc}:{parsed.port}"
    path = parsed.path if url == HAYAHORA_STATUS_JSON_URL else ""
    return urlunparse((parsed.scheme, redacted_netloc, path, "", "", ""))


def load_feed_snapshot(config: Config) -> FeedSnapshot:
    """Download and validate the Hayahora status feed."""

    logger = logging.getLogger("stopliga.feed")
    log_event(
        logger,
        logging.DEBUG,
        "feed_check",
        status_url=_safe_log_url(config.status_url),
    )
    scan = None
    dns_host = _parse_dns_feed_host(config.status_url)
    if dns_host is not None and dns_host != HAYAHORA_DNS_STATUS_HOST:
        status_payload, is_blocked = load_status_snapshot(config)
    else:
        scan = _load_structured_hayahora_status(config)
        status_payload = scan.payload
    if not isinstance(status_payload.get("data"), list):
        raw_status, is_blocked = parse_status_payload_value(status_payload)
        text = fetch_text(
            config.ip_list_url,
            timeout=config.request_timeout,
            retries=config.retries,
            verify_tls=config.feed_verify_tls,
            max_bytes=config.max_response_bytes,
            allow_private_hosts=config.feed_allow_private_hosts,
            ca_file=config.feed_ca_file,
        )
        destinations, raw_lines, invalid_entries = parse_ip_list(
            text, policy=config.invalid_entry_policy, max_destinations=config.max_destinations
        )
        if is_blocked and not destinations and config.strict_feed_consistency:
            raise InvalidFeedError("Blocking is active but the legacy IP list is empty")
        return FeedSnapshot(
            is_blocked,
            bool(is_blocked and destinations),
            destinations,
            raw_status,
            raw_lines,
            len(destinations),
            len(invalid_entries),
            invalid_entries,
            stable_hash(destinations),
            stable_hash({"status": raw_status, "destinations": destinations}),
        )
    destinations, raw_lines, invalid_entries = extract_hayahora_active_ips(
        scan if scan is not None else status_payload,
        isp=config.hayahora_isp,
        lookback_hours=config.hayahora_lookback_hours,
        invalid_entry_policy=config.invalid_entry_policy,
        max_destinations=config.max_destinations,
    )
    raw_status, is_blocked = parse_status_payload_value(
        status_payload, other_providers=scan.other_providers if scan is not None else None
    )
    if raw_status is status_payload:
        raw_status = _summarize_hayahora_active_status(
            status_payload,
            is_blocked=is_blocked,
            active_ip_count=len(destinations),
            inspected_entries=raw_lines,
            strategy="explicit-status-field",
        )
    else:
        raw_status = dict(raw_status)
        raw_status.setdefault("activeDestinationCount", len(destinations))
        raw_status.setdefault("inspectedEntryCount", raw_lines)
    desired_enabled = bool(is_blocked and destinations)
    snapshot = FeedSnapshot(
        is_blocked=is_blocked,
        desired_enabled=desired_enabled,
        destinations=destinations,
        raw_status=raw_status,
        raw_line_count=raw_lines,
        valid_count=len(destinations),
        invalid_count=len(invalid_entries),
        invalid_entries=invalid_entries,
        destinations_hash=stable_hash(destinations),
        feed_hash=stable_hash(
            {
                "status": raw_status,
                "desired_enabled": desired_enabled,
                "destinations": destinations,
            }
        ),
    )
    log_event(
        logger,
        logging.DEBUG,
        "feed_loaded",
        destination_source="hayahora_active",
        hayahora_isp=config.hayahora_isp,
        hayahora_lookback_hours=config.hayahora_lookback_hours,
        is_blocked=is_blocked,
        desired_enabled=desired_enabled,
        raw_lines=raw_lines,
        valid_destinations=snapshot.valid_count,
        invalid_destinations=snapshot.invalid_count,
        feed_hash=snapshot.feed_hash,
    )
    if snapshot.invalid_count:
        log_event(
            logger,
            logging.WARNING,
            "feed_invalid_entries_ignored",
            invalid_count=snapshot.invalid_count,
        )
    return snapshot
