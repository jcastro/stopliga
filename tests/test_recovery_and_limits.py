"""State ownership, transport diagnostics and input bounds."""

from dataclasses import replace
from unittest.mock import patch
from urllib.error import URLError

import pytest

from stopliga.config import validate_config
from stopliga.errors import ConfigError, NetworkError
from stopliga.feed import fetch_text
from stopliga.models import Config
from stopliga.notifier import _post_json
from stopliga.service import StopLigaService
from tests.test_runtime_regressions import config_in, result
from tests.test_unifi_route_backend import ACTIVE, ROUTE, Controller


@pytest.mark.parametrize("change", [{"site": "second"}, {"route_name": "Other route"}])
def test_feed_failure_does_not_assign_the_last_verified_id_to_a_new_route(tmp_path, change):
    controller = Controller(tmp_path)
    controller.routes["legacy"] = [ROUTE]
    controller.sync("legacy", ACTIVE)
    previous = controller.store.load()
    service = StopLigaService(replace(controller.config, unifi_route_backend="v2", **change))
    with patch("stopliga.service.load_feed_snapshot", side_effect=NetworkError("down")), pytest.raises(NetworkError):
        service.run_once()
    failed = controller.store.load()
    assert failed["status"] == "error"
    for field in ("route_name", "site", "last_backend", "last_route_id"):
        assert failed[field] == previous[field]
    assert controller.sync("v2", ACTIVE, **change).created


@pytest.mark.parametrize("backend", ["omada", "opnsense"])
def test_other_routers_do_not_read_or_erase_unifi_bootstrap_guard(tmp_path, backend):
    service = StopLigaService(config_in(tmp_path, router_type=backend))
    store = service.bootstrap_guard_store
    guard = {
        "bootstrap_source": "clients",
        "bootstrap_network_id": "vpn",
        "bootstrap_target_macs": ["00:11:22:33:44:55"],
    }
    store.write_payload(guard)
    with patch.object(store, "load", wraps=store.load) as read:
        service._write_bootstrap_guard(result())
        assert service._sync_guard({}) == {}
        read.assert_not_called()
    assert store.load() == guard


@pytest.mark.parametrize("field", ["request_timeout", "notification_timeout", "interval_seconds"])
def test_unrepresentable_wait_is_rejected_at_configuration_time(field):
    with pytest.raises(ConfigError, match=field):
        validate_config(Config(run_mode="loop", **{field: 10**80}), validate_connection=False)


@pytest.mark.parametrize("suffix", ["?key=value", "#anchor"])
def test_gotify_base_url_must_allow_appending_message(suffix):
    with pytest.raises(ConfigError, match="gotify_url"):
        validate_config(
            Config(gotify_url="https://push.invalid/prefix" + suffix, gotify_token="dummy"), validate_connection=False
        )


@pytest.mark.parametrize("field", ["state_file", "lock_file", "bootstrap_guard_file"])
def test_directory_is_not_a_valid_runtime_file(tmp_path, field):
    with pytest.raises(ConfigError, match="regular file"):
        validate_config(Config(**{field: tmp_path}), validate_connection=False)


@pytest.mark.parametrize("channel", ["feed", "notification"])
def test_transport_diagnostics_do_not_repeat_paths_or_upstream_details(channel):
    url = "https://service.invalid/private-path?token=private-query"
    with (
        patch("urllib.request.build_opener") as build,
        patch("stopliga." + ("feed" if channel == "feed" else "notifier") + ".sleep_with_backoff"),
        patch("stopliga." + ("feed" if channel == "feed" else "notifier") + ".log_event") as log,
        pytest.raises(NetworkError) as caught,
    ):
        build.return_value.open.side_effect = URLError("private-detail")
        if channel == "feed":
            fetch_text(url, timeout=1, retries=2, verify_tls=True, max_bytes=1024)
        else:
            _post_json(url, {}, timeout=1, retries=2, verify_tls=True, ca_file=None)
    assert log.call_count == 1
    assert "private-" not in str(log.call_args) + str(caught.value)
    assert "service.invalid" in str(caught.value)
    assert "URLError" in str(caught.value)


def test_in_flight_write_keeps_current_site_without_the_old_identity(tmp_path):
    service = StopLigaService(config_in(tmp_path, site="new-site"))
    service._write_state(
        status="applying",
        partial_failure=True,
        reconciliation_required=True,
        previous_state={
            "route_name": "StopLiga",
            "site": "original",
            "last_backend": "legacy-rest-trafficroute",
            "last_route_id": "old-id",
            "bootstrap_source": "clients",
            "bootstrap_network_id": "old-network",
            "bootstrap_target_macs": ["00:11:22:33:44:55"],
        },
    )
    state = service.state_store.load()
    assert state["reconciliation_required"] and state["site"] == "new-site"
    assert not any(
        state.get(field)
        for field in (
            "last_backend",
            "last_route_id",
            "bootstrap_source",
            "bootstrap_network_id",
            "bootstrap_target_macs",
        )
    )


def test_previously_working_gotify_subpath_is_supported():
    validate_config(Config(gotify_url="https://push.invalid/prefix", gotify_token="dummy"), validate_connection=False)


def test_invalid_notification_request_does_not_report_an_oversized_response():
    with patch("urllib.request.Request", side_effect=ValueError("private-key")), pytest.raises(NetworkError) as caught:
        _post_json("https://server.invalid/private-path", {}, timeout=1, retries=1, verify_tls=True, ca_file=None)
    assert "private" not in str(caught.value)
    assert "request" in str(caught.value)
