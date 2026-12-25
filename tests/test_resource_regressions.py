"""Regression cases for bounded processing and failures before remote writes."""

from datetime import datetime, timezone
import gzip
import io
import json
from unittest.mock import Mock, patch

import pytest

from stopliga.config import build_parser, load_config, validate_config
from stopliga.errors import (
    ConfigError,
    DiscoveryError,
    DuplicateRouteError,
    InvalidFeedError,
    NetworkError,
    RemoteRequestError,
    StateError,
    UnsupportedRouteShapeError,
)
from stopliga.feed import load_feed_snapshot
from stopliga.healthcheck import main as healthcheck
from stopliga.models import Config, FeedSnapshot, SiteContext
from stopliga.notifier import _send_notification_message
from stopliga.opnsense import OPNsenseClient, parse_alias_content, sync_opnsense
from stopliga.routers.omada import OmadaClient
from stopliga.routers.unifi import UniFiClient, V2TrafficRoutesBackend
from stopliga.state import MAX_STATE_FILE_BYTES, FileLock, StateStore
from stopliga.utils import read_limited, sleep_with_backoff
from tests.test_integration import FakeState, TestServer


NOW = "2026-04-23T09:30:00Z"
OLD = "2026-04-21T09:30:00Z"


def row(ip, isp="A", stamp=NOW):
    return {"ip": ip, "description": "Cloudflare", "isp": isp, "stateChanges": [{"timestamp": stamp, "state": True}]}


def snapshot(raw, *, compressed=False, **settings):
    body = raw.encode()
    response = io.BytesIO(gzip.compress(body) if compressed else body)
    response.headers = {"Content-Length": str(len(response.getvalue()))}
    if compressed:
        response.headers["Content-Encoding"] = "gzip"
    with patch("stopliga.feed.urllib.request.build_opener") as factory:
        factory.return_value.open.return_value = response
        return load_feed_snapshot(Config(**settings))


@pytest.mark.parametrize("compressed", [True, False])
@pytest.mark.parametrize("header_first", [True, False])
def test_latest_in_window_is_kept_across_operators_and_canonical_forms(compressed, header_first):
    rows = [
        row("192.0.2.1", "A"),
        row("192.0.2.1", "B", OLD),
        row("2001:0db8::1", "C", OLD),
        row("2001:db8::1", "D"),
        row("192.0.2.7/24", "A"),
        row("192.0.2.8/24", "A"),
        row("bad", "A", OLD),
        row("bad", "A"),
        row("bad", "B"),
    ]
    doc = {"lastUpdate": NOW, "data": rows} if header_first else {"data": rows, "lastUpdate": NOW}
    s = snapshot(json.dumps(doc), compressed=compressed, invalid_entry_policy="ignore", max_destinations=3)
    assert s.destinations == ["192.0.2.0/24", "192.0.2.1", "2001:db8::1"]
    assert s.invalid_entries == ["bad", "bad"]
    assert s.raw_status["activeIpCount"] == 3 and not s.is_blocked
    assert s.raw_line_count == len(rows)


def test_isp_filter_preserves_global_evidence_and_selected_cutoff():
    rows = [row("188.114.96.5", "DIGI", OLD), row("188.114.96.5", "Orange"), row("188.114.97.5", "Orange")]
    s = snapshot(json.dumps({"data": rows, "lastUpdate": NOW}), hayahora_isp=" digi ")
    assert s.is_blocked and not s.desired_enabled and s.destinations == []


@pytest.mark.parametrize(
    "data",
    [
        '[{"ip":"192.0.2.1","ip":"192.0.2.2"}]',
        '[{"stateChanges":[{"state":true,"state":false}]}]',
        '[{"stateChanges":[{"timestamp":"2026-04-23T10:00:00Z"}]}]',
        '[{"ip":"192.0.2.1"}]',
        '[{"stateChanges":[{"timestamp":"2026-04-23T09:00:00Z","state":true}]}]',
        '[{"stateChanges":{},"ip":"192.0.2.1"}]',
        '[{"stateChanges":[null]}]',
        '[{"stateChanges":[],"stateChanges":[]}]',
        '[{"stateChanges":[{"timestamp":"bad","state":true}]}]',
        '[{"stateChanges":[{"timestamp":"2026-04-23T09:00:00Z","state":{}}]}]',
        '[{"stateChanges":[{"timestamp":"2026-04-23T09:00:00Z"}]}]',
        "[null]",
        "{}",
    ],
)
def test_invalid_history_cannot_be_mistaken_for_inactive_feed(data):
    with pytest.raises(InvalidFeedError):
        snapshot('{"lastUpdate":"' + NOW + '","data":' + data + "}")


def test_impossible_timestamp_offset_does_not_crash_loop():
    with pytest.raises(InvalidFeedError):
        snapshot('{"lastUpdate":"0001-01-01T00:00:00+05:00","data":[]}')


def test_limits_include_the_compressed_wire_size_and_reported_length():
    with pytest.raises(ValueError, match="Content-Length"):
        read_limited(io.BytesIO(b"abcd"), max_bytes=8, content_length="3")
    assert read_limited(io.BytesIO(b"abcd"), max_bytes=4, content_length="4") == b"abcd"


def test_retry_delay_is_bounded_even_for_large_attempts():
    with patch("stopliga.utils.time.sleep") as sleep:
        sleep_with_backoff(2048)
    assert 12 <= sleep.call_args.args[0] <= 12.5


@pytest.mark.parametrize("backend", ["unifi", "omada", "opnsense"])
def test_missing_controller_ca_is_recoverable(tmp_path, backend):
    cfg = Config(
        router_type=backend,
        omada_base_url="https://controller.invalid",
        **{backend + "_ca_file": tmp_path / "missing.pem"},
    )
    factory = {"unifi": UniFiClient, "omada": OmadaClient, "opnsense": OPNsenseClient}[backend]
    with pytest.raises(NetworkError, match="controller TLS"):
        factory(cfg)


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_invalid_unifi_port_rejected(port):
    with pytest.raises(ConfigError, match="port"):
        validate_config(Config(port=port), validate_connection=False)


@pytest.mark.parametrize("name", ["ntfy", "gotify"])
def test_invalid_notification_port_rejected(name):
    fields = {"ntfy_topic": "alerts"} if name == "ntfy" else {"gotify_token": "test"}
    fields[name + "_url"] = "https://example.invalid:99999"
    with pytest.raises(ConfigError, match="port"):
        validate_config(Config(**fields), validate_connection=False)


@pytest.mark.parametrize("value", ["inf", "nan", "2.5"])
def test_toml_integer_must_be_finite_and_whole(tmp_path, value):
    path = tmp_path / "test.toml"
    path.write_text(f"[app]\ninterval_seconds = {value}\n")
    with pytest.raises(ConfigError, match="interval_seconds"):
        load_config(build_parser().parse_args(["--config", str(path)]), {}, validate=False)


@pytest.mark.parametrize("alias", ["parent", "link", "hardlink"])
def test_lock_cannot_alias_saved_state(tmp_path, alias):
    state = tmp_path / "saved.json"
    state.write_text('{"status":"applying"}')
    lock = tmp_path / "lock"
    if alias == "parent":
        lock.mkdir()
        lock = lock / ".." / state.name
    elif alias == "hardlink":
        lock.hardlink_to(state)
    else:
        lock.symlink_to(state)
    with pytest.raises(ConfigError, match="different paths"):
        validate_config(Config(state_file=state, lock_file=lock), validate_connection=False)
    assert "applying" in state.read_text()


def test_oversized_write_cannot_replace_the_journal(tmp_path):
    store = StateStore(tmp_path / "state")
    old = {"status": "applying", "reconciliation_required": True}
    store.write_payload(old)
    with pytest.raises(StateError):
        store.write_payload({"error": "a" * MAX_STATE_FILE_BYTES})
    assert store.load() == old


def test_fsync_failure_keeps_original_and_cleans_temp(tmp_path):
    store = StateStore(tmp_path / "state")
    store.write_payload({"status": "success"})
    with patch("stopliga.state.os.fsync", side_effect=OSError("disk full")), pytest.raises(StateError):
        store.write_payload({"status": "applying"})
    assert store.load() == {"status": "success"}
    assert list(tmp_path.iterdir()) == [store.path]


def test_missing_writable_parent_maps_to_domain_error(tmp_path):
    parent = tmp_path / "file"
    parent.touch()
    with pytest.raises(StateError):
        StateStore(parent / "s").write_payload({})
    with pytest.raises(StateError):
        FileLock(parent / "l").acquire()


def test_probe_rejects_bad_types_and_deep_json(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    state = tmp_path / "state"
    monkeypatch.delenv("STOPLIGA_HEALTHCHECK_FILE", raising=False)
    monkeypatch.setenv("STOPLIGA_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("STOPLIGA_STATE_FILE", str(state))
    cfg.write_text('app="wrong"')
    assert healthcheck() == 1
    cfg.write_text("[app]\ninterval_seconds=inf\n")
    assert healthcheck() == 1
    cfg.write_text("[app]\n")
    StateStore(state).write_payload({"status": [], "last_success_at": datetime.now(timezone.utc).isoformat()})
    assert healthcheck() == 1
    state.write_text("[" * 2000 + "]" * 2000)
    assert healthcheck() == 1


@pytest.mark.parametrize("enabled", [None, "false", 0])
def test_unifi_needs_an_unambiguous_original_state_before_writing(enabled):
    client = Mock(config=Config())
    backend = V2TrafficRoutesBackend(client, SiteContext("default", "site"))
    route = {"_id": "r", "enabled": enabled, "trafficMatchingListId": "l"}
    with pytest.raises(UnsupportedRouteShapeError, match="enabled"):
        backend.build_plan("/routes", route, ["192.0.2.2"], True)
    client.request.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"totalCount": 2, "data": [{"_id": "1"}]}, DiscoveryError),
        ({"totalCount": False, "data": []}, DiscoveryError),
        ({"data": [{"_id": "1"}, {"id": "1"}]}, DuplicateRouteError),
        ({"data": [{"description": "StopLiga"}]}, UnsupportedRouteShapeError),
    ],
)
def test_unifi_rejects_ambiguous_route_inventory(payload, error):
    client = Mock(config=Config())
    client.request.return_value = payload
    backend = V2TrafficRoutesBackend(client, SiteContext("default", "site"))
    with pytest.raises(error):
        backend.list_routes()
    assert client.request.call_count == 1 and client.request.call_args.args[0] == "GET"


@pytest.mark.parametrize("key", ["ipOrSubnet", "ip_or_subnet", "ip", "value"])
def test_unifi_address_shape_and_rollback_are_independent(key):
    client = Mock(config=Config())
    backend = V2TrafficRoutesBackend(client, SiteContext("default", "site"))
    entry = {key: "192.0.2.1", "ipVersion": "IPv4", "ports": [443]}
    route = {
        "_id": "r",
        "description": "StopLiga",
        "enabled": True,
        "destination": {"items": [entry], "info": "ignored"},
    }
    plan = backend.build_plan("/routes", route, ["2001:db8::2"], True)
    address = plan.route_payload["destination"]["items"][0]
    assert address == {key: "2001:db8::2", "ipVersion": "IPv6", "ports": [443]}
    address["ports"].append(80)
    assert entry["ports"] == [443]
    entry["ports"].clear()
    assert plan.raw_route["destination"]["items"][0]["ports"] == [443]
    assert "info" not in plan.raw_route["destination"]
    assert "_id" not in plan.raw_route


@pytest.mark.parametrize(
    "payload", [None, {}, {"rows": None}, {"rows": [None]}, {"rows": [], "total": False}, {"rows": [], "total": 0.1}]
)
def test_opnsense_incomplete_search_is_not_absence(payload):
    client = OPNsenseClient(Config(opnsense_host="fw.invalid"))
    with patch.object(client, "request", return_value=payload):
        for search in (client.search_alias, client.search_rule):
            with pytest.raises(RemoteRequestError):
                search("StopLiga")


@pytest.mark.parametrize("kind", ["rule", "alias"])
@pytest.mark.parametrize("invalid", [None, False, [], " ", "../other"])
def test_opnsense_rejects_invalid_identifiers_before_writes(kind, invalid):
    client = Mock(spec=OPNsenseClient)
    client.search_rule.return_value = {"uuid": invalid if kind == "rule" else "r", "enabled": False}
    client.search_alias.return_value = {"uuid": invalid if kind == "alias" else "a"}
    snapshot = FeedSnapshot(True, True, ["192.0.2.1"], {}, 1, 1, 0, [], "h", "h")
    with pytest.raises(DiscoveryError, match="UUID"):
        sync_opnsense(Config(router_type="opnsense"), snapshot, client=client)
    client.get_alias_item.assert_not_called()
    client.update_alias_content.assert_not_called()
    client.create_alias.assert_not_called()
    client.toggle_rule.assert_not_called()


def test_opnsense_never_copies_null_to_the_rollback_as_a_string():
    with pytest.raises(RemoteRequestError):
        parse_alias_content({"content": ["192.0.2.1", None]})


def test_opnsense_rejects_missing_content_but_accepts_empty_alias():
    client = OPNsenseClient(Config(opnsense_host="fw.invalid"))
    with patch.object(client, "request", side_effect=[{"alias": {}}, {"alias": {"content": []}}]):
        with pytest.raises(RemoteRequestError):
            client.get_alias_item("a")
        assert client.get_alias_item("a") == {"content": []}


@pytest.mark.parametrize("total", [False, -1, 0, 1.5, "bad"])
def test_omada_refuses_inconsistent_totals(total):
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    with patch.object(client, "request", return_value={"result": {"data": [{"id": "a"}], "totalRows": total}}):
        with pytest.raises(RemoteRequestError):
            client._paged_records("/groups")


def test_omada_reuses_declared_total_and_checks_the_final_page():
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    first = {"result": {"data": [{"id": "1", "name": "A"}], "totalRows": "2"}}
    with patch.object(client, "request", side_effect=[first, {"result": {"data": [{"id": "2"}]}}]):
        assert len(client._paged_records("/test")) == 2
    for last in [
        {"data": [{"name": "A", "id": "1"}]},
        {"data": []},
        {"data": [{"id": "2"}], "totalRows": 4},
        {"data": [None]},
    ]:
        with patch.object(client, "request", side_effect=[first, {"result": last}]), pytest.raises(RemoteRequestError):
            client._paged_records("/test")


def test_omada_rejects_overlapping_pages_even_when_names_change():
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    pages = [
        {"result": {"data": [{"id": "1"}, {"id": "2", "name": "A"}], "totalRows": 4}},
        {"result": {"data": [{"id": "2", "name": "B"}, {"id": "3"}], "totalRows": 4}},
    ]
    with patch.object(client, "request", side_effect=pages), pytest.raises(RemoteRequestError, match="repeated"):
        client._paged_records("/groups")


def test_omada_detects_repeated_pages_without_ids():
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    page = {"result": {"data": [{"name": "A"}], "totalRows": 2}}
    with patch.object(client, "request", return_value=page), pytest.raises(RemoteRequestError, match="repeated"):
        client._paged_records("/groups")


def test_ntfy_redirect_cannot_acknowledge_delivery():
    state = FakeState(status_payload={"isBlocked": False}, ip_lines=[], route=None)
    with TestServer(state, https=False) as server:
        config = Config(
            ntfy_url=server.base_url + "/webhook-redirect/test", ntfy_topic="test", ntfy_allow_plain_http=True
        )
        sent = _send_notification_message(config, title="StopLiga", message="test", raise_on_failure=False)
    assert sent.delivered_providers == () and "ntfy" in sent.failures
    assert not any("/webhook/redirect-target" in entry for entry in state.request_log)
