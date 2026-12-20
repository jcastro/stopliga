"""Notification localization without changing the webhook event contract."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from stopliga.config import build_parser, load_config, validate_config
from stopliga.errors import ConfigError, NetworkError
from stopliga.models import Config, SyncResult
from stopliga.notifier import (
    build_notification_message,
    build_startup_notification_message,
    send_notifications,
    send_startup_notification,
)


ENV = {"UNIFI_HOST": "controller.invalid", "UNIFI_API_KEY": "test"}
CHANNELS = Config(
    run_mode="loop",
    route_name="Mi ruta",
    gotify_url="https://gotify.invalid",
    gotify_token="test",
    ntfy_url="https://ntfy.invalid",
    ntfy_topic="test",
    telegram_bot_token="test",
    telegram_chat_id="42",
    webhook_url="https://hook.invalid",
)
BLOCK = SyncResult(
    "local", "Mi ruta", "r", "test", True, False, False, True, False, 2, 1, 0, "h", "h", "ok", is_blocked=True
)


def test_language_default_and_precedence(tmp_path):
    parser = build_parser()
    assert load_config(parser.parse_args([]), ENV).language == "en"
    path = tmp_path / "config.toml"
    path.write_text('[notifications]\nlanguage = "es"\n')
    args = ["--config", str(path)]
    assert load_config(parser.parse_args(args), ENV).language == "es"
    env = {**ENV, "STOPLIGA_LANGUAGE": " EN "}
    assert load_config(parser.parse_args(args), env).language == "en"
    assert load_config(parser.parse_args([*args, "--language", "ES"]), env).language == "es"
    assert load_config(parser.parse_args([]), {**ENV, "STOPLIGA_LANGUAGE": " es "}).language == "es"


def test_invalid_language_rejected(tmp_path):
    parser = build_parser()
    path = tmp_path / "config.toml"
    path.write_text("[notifications]\nlanguage = false\n")
    with pytest.raises(ConfigError, match="language"):
        load_config(parser.parse_args(["--config", str(path)]), ENV)
    with pytest.raises(ConfigError, match="language"):
        load_config(parser.parse_args([]), {**ENV, "STOPLIGA_LANGUAGE": "xx"})
    with pytest.raises(ConfigError, match="language"):
        validate_config(Config(language="xx"), validate_connection=False)
    with pytest.raises(SystemExit):
        parser.parse_args(["--language", "xx"])


def capture(config, result=None):
    with (
        patch("stopliga.notifier._post_json", return_value={"ok": True, "result": {"message_id": 7}}) as post,
        patch("stopliga.notifier._post_webhook") as hook,
    ):
        if result is None:
            send_startup_notification(config)
        else:
            state = send_notifications(config, result, {"last_is_blocked": not result.is_blocked})
            assert set(state.delivered_providers) == {"ntfy", "gotify", "telegram", "webhook"}
        hook.assert_called_once()
        data = hook.call_args.args[1]
        assert post.call_count == 3
        for call in post.call_args_list:
            payload = call.args[1]
            if "chat_id" in payload:
                assert payload["chat_id"] == "42"
                assert payload["text"] == data["message"]
            else:
                assert payload["message"] == data["message"]
                assert payload["title"] == data["title"]
        return data


@pytest.mark.parametrize("result", [None, BLOCK, replace(BLOCK, is_blocked=False, desired_enabled=False)])
def test_spanish_all_channels_keep_structured_webhook_fields(result):
    en = capture(CHANNELS, result)
    es = capture(replace(CHANNELS, language="es"), result)
    assert "Mi ruta" in es["message"] and "Ruta: Mi ruta" in es["message"]
    assert "todos los operadores activos · últimas 24 horas" in es["message"]
    for field in ("message", "title", "timestamp"):
        assert field in en and field in es
    assert {k: v for k, v in es.items() if k not in ("title", "message", "timestamp")} == {
        k: v for k, v in en.items() if k not in ("title", "message", "timestamp")
    }
    if result is None:
        assert es["event"] == "startup" and es["mode"] == "loop"
        assert en["title"] == "StopLiga Startup" and "Startup notification test" in en["message"]
        assert es["title"] == "StopLiga arrancado" and "StopLiga arrancado" in es["message"]
        assert "Controlador: UniFi" in es["message"] and "Modo: continuo" in es["message"]
        assert "Canales: Gotify, ntfy, Telegram, Webhook" in es["message"]
    else:
        assert es["event"] == "block_status_changed"
        assert es["is_blocked"] is result.is_blocked
        assert es["destination_scope"] == "ISP: all active ISPs / last 24h"
        assert "Block status:" in en["message"] and "Block status:" not in es["message"]
        before, after = ("INACTIVO", "ACTIVO") if result.is_blocked else ("ACTIVO", "INACTIVO")
        assert f"Estado del bloqueo: {before} -> {after}" in es["message"]
        assert f"Bloqueo: {after}" in es["message"]
        assert "Destinos previstos: 2" in es["message"]


@pytest.mark.parametrize(("router", "name"), [("unifi", "UniFi"), ("omada", "Omada"), ("opnsense", "OPNsense")])
def test_spanish_single_operator_and_hour(router, name):
    cfg = replace(CHANNELS, language="es", router_type=router, hayahora_isp="DIGI", hayahora_lookback_hours=1)
    message = build_startup_notification_message(cfg)
    assert f"Controlador: {name}" in message
    assert "Alcance: DIGI · última hora" in message
    assert "ISP: DIGI / last 1h" == capture(cfg, BLOCK)["destination_scope"]


def test_spanish_destination_changes_and_initial_status():
    cfg = replace(CHANNELS, language="es")
    result = replace(BLOCK, added_destinations=1, removed_destinations=2)
    message = build_notification_message(cfg, result, {})
    assert "Estado del bloqueo: ACTIVO" in message
    assert "Destinos: +1 añadido, -2 eliminados" in message
    result = replace(BLOCK, added_destinations=2, removed_destinations=1)
    message = build_notification_message(cfg, result, {}, include_block_status=False)
    assert "Destinos: +2 añadidos, -1 eliminado" in message
    assert "Estado del bloqueo:" not in message
    assert build_notification_message(cfg, BLOCK, {"last_is_blocked": True}) is None


def test_spanish_retry_only_failed_channel():
    cfg = replace(CHANNELS, language="es")
    prior = {
        "last_is_blocked": True,
        "last_notified_blocked": {"gotify": True, "ntfy": True, "webhook": True},
        "notification_pending": {"telegram": True},
    }
    with (
        patch("stopliga.notifier._post_json", side_effect=[NetworkError("test"), {"ok": True}]) as post,
        patch("stopliga.notifier._post_webhook") as hook,
    ):
        assert send_notifications(cfg, BLOCK, prior).failures == {"telegram": "test"}
        assert send_notifications(cfg, BLOCK, prior).delivered_providers == ("telegram",)
        assert post.call_count == 2
        for call in post.call_args_list:
            assert "Estado del bloqueo: INACTIVO -> ACTIVO" in call.args[1]["text"]
        hook.assert_not_called()
