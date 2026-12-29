"""Defensive checks around inventory, verification and cleanup."""

import io
import ipaddress
import random
import time
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from stopliga.errors import AuthenticationError, DiscoveryError, PartialUpdateError, RemoteRequestError
from stopliga.models import Config, FeedSnapshot, SiteContext
from stopliga.opnsense import OPNsenseClient
from stopliga.routers.omada import (
    OmadaClient,
    OmadaRouterDriver,
    OmadaSite,
    OmadaTarget,
    _collapse_destinations,
    _group_destinations,
    _normalize_policy_payload,
)
from stopliga.routers.unifi import LinkedTrafficMatchingListHelper, entries_match_desired_ips
from stopliga.schedule import inactive_snapshot


def group(identity="g1", name="StopLiga [001]", ip="192.0.2.1"):
    return {"groupId": identity, "name": name, "type": 0, "ipList": [{"ip": ip, "mask": 32}]}


def setup_driver():
    driver = OmadaRouterDriver(Config(router_type="omada", route_name="StopLiga"))
    client = Mock(spec=OmadaClient)
    driver._client = client
    driver._client_started = time.monotonic()
    client.resolve_site.return_value = OmadaSite("s", "default")
    target = OmadaTarget(kind="wan", target_id="wan", label="wan")
    driver._resolve_target = Mock(return_value=target)
    driver._resolve_source_network_ids = Mock(return_value=["lan"])
    route = driver._desired_route_payload(target=target, source_ids=["lan"], destination_ids=["g1"], enabled=True)
    route["id"] = "policy"
    client.list_policy_routes.return_value = [route]
    client.list_groups.return_value = [group()]
    return driver, client, route


def sync(driver, active=True):
    snapshot = FeedSnapshot(True, True, ["192.0.2.1"], {}, 1, 1, 0, [], "h", "h") if active else inactive_snapshot()
    return driver.sync(snapshot, {}, guard_writer=Mock(), guard_clearer=Mock())


@pytest.mark.parametrize(
    "changes",
    [
        {"ipList": None},
        {"ipList": {}},
        {"ipList": [None]},
        {"ipList": [{"mask": 24}]},
        {"ipList": [{"ip": "bad", "mask": 24}]},
        {"ipList": [{"ip": "::1", "mask": 128}]},
        {"ipList": [{"ip": "10.0.0.1", "mask": False}]},
        {"ipList": [{"ip": "10.0.0.1", "mask": 33}]},
        {"groupId": None},
        {"type": None},
        {"type": False},
    ],
)
def test_malformed_omada_group_cannot_supply_a_rollback(changes):
    driver, client, _ = setup_driver()
    client.list_groups.return_value = [{**group(), **changes}]
    with pytest.raises((RemoteRequestError, DiscoveryError)):
        sync(driver)
    client.update_group.assert_not_called()
    client.create_group.assert_not_called()
    client.update_policy_route.assert_not_called()


def test_explicit_empty_group_and_sorted_deduplicated_networks():
    assert _group_destinations({"ipList": []}) == []
    assert _group_destinations({"ipList": [{"ip": "192.0.2.10", "mask": 24}, {"ip": "192.0.2.5", "mask": 24}]}) == [
        "192.0.2.0/24"
    ]


@pytest.mark.parametrize("groups", [[], [group(), group("g1", "another group")]])
def test_omada_missing_reference_or_duplicate_group_id_stops_before_writing(groups):
    driver, client, _ = setup_driver()
    client.list_groups.return_value = groups
    with pytest.raises((RemoteRequestError, DiscoveryError)):
        sync(driver)
    client.create_group.assert_not_called()
    client.update_group.assert_not_called()


@pytest.mark.parametrize(
    "field,bad",
    [
        ("destinationType", None),
        ("sourceType", True),
        ("interfaceType", "bad"),
        ("sourceIds", [None]),
        ("destinationIds", "g1"),
        ("protocols", [True]),
        ("backupInterface", "false"),
    ],
)
def test_invalid_omada_policy_fields_are_not_defaulted(field, bad):
    with pytest.raises(RemoteRequestError):
        _normalize_policy_payload({"name": "policy", "status": True, field: bad})


def test_omada_route_without_id_stops_before_updating_a_group():
    driver, client, route = setup_driver()
    route.pop("id")
    client.list_groups.return_value = [group(ip="192.0.2.2")]
    with pytest.raises((DiscoveryError, RemoteRequestError)):
        sync(driver)
    client.update_group.assert_not_called()


def test_omada_preserves_an_extra_group_newly_referenced_during_sync():
    driver, client, route = setup_driver()
    extra = group("g2", "StopLiga [002]")
    client.list_groups.return_value = [group(), extra]
    client.list_policy_routes.side_effect = [
        [route],
        [route, {"id": "other", "name": "other", "destinationIds": ["g2"]}],
    ]
    assert not sync(driver).changed
    client.delete_group.assert_not_called()


def test_omada_preserves_an_extra_group_renamed_during_sync():
    driver, client, _ = setup_driver()
    client.list_groups.side_effect = [[group(), group("g2", "StopLiga [002]")], [group(), group("g2", "manual")]]
    assert not sync(driver).changed
    client.delete_group.assert_not_called()


def test_omada_shared_group_only_is_a_real_noop():
    driver, client, route = setup_driver()
    client.list_groups.return_value = [group(), group("g2", "StopLiga [002]")]
    client.list_policy_routes.return_value = [route, {"id": "other", "name": "other", "sourceIds": ["g2"]}]
    assert not sync(driver).changed
    client.delete_group.assert_not_called()
    client.list_groups.assert_called_once()
    client.list_policy_routes.assert_called_once()


def test_omada_disable_must_confirm_same_route_id():
    driver, client, route = setup_driver()
    client.list_policy_routes.side_effect = [[route], [dict(route, id="replacement", status=False)]]
    with pytest.raises(RemoteRequestError):
        sync(driver, active=False)
    client.update_policy_route.assert_called_once()


def test_omada_readback_with_replaced_route_never_cleans_up():
    driver, client, route = setup_driver()
    client.list_groups.return_value = [group(), group("g2", "StopLiga [002]")]
    client.list_policy_routes.side_effect = [[route], [dict(route, id="replacement")]]
    with pytest.raises(PartialUpdateError):
        sync(driver)
    client.delete_group.assert_not_called()


def test_omada_collapse_equals_stdlib_on_arbitrary_cidrs_and_runs():
    rng = random.Random(137)
    cases = [
        [],
        ["0.0.0.0", "255.255.255.255"],
        ["10.0.0.0/8", "0.0.0.0/0", "10.3.4.5"],
        ["192.0.2.1/24", "192.0.3.0/24", "192.0.3.0/24"],
    ]
    for _ in range(60):
        tokens = [
            str(ipaddress.IPv4Address(0xC0000000 + rng.randrange(1024))) + rng.choice(["", "", "/32", "/31", "/28"])
            for _ in range(rng.randrange(1, 90))
        ]
        cases.append(tokens)
    for tokens in cases:
        expected = [str(n) for n in ipaddress.collapse_addresses(ipaddress.ip_network(t, strict=False) for t in tokens)]
        assert _collapse_destinations(tokens) == expected


@pytest.mark.parametrize("code", [True, {}, 1.1, "bad", "-1005"])
def test_omada_does_not_ignore_malformed_or_string_error_codes(code):
    with pytest.raises(RemoteRequestError):
        OmadaClient._raise_if_api_error({"errorCode": code})


def test_omada_truncated_http_error_does_not_escape_the_loop():
    client = OmadaClient(Config(omada_base_url="https://controller.invalid", retries=1))
    response = HTTPError("https://controller.invalid", 503, "failure", {}, io.BytesIO(b""))
    with (
        patch.object(client, "authenticate"),
        patch("stopliga.routers.omada.urllib.request.urlopen", side_effect=response),
        patch("stopliga.routers.omada.read_limited", side_effect=ConnectionResetError),
    ):
        with pytest.raises(RemoteRequestError):
            client.request("GET", "/list")
    assert response.closed


@pytest.mark.parametrize("key", ["id", "_id"])
def test_unifi_linked_list_identity_is_verified(key):
    client = Mock(config=Config())
    client.discover_network_prefix.return_value = "/proxy/network"
    client.request.return_value = {"data": {key: "other", "type": "IPV4_ADDRESSES", "items": ["192.0.2.1"]}}
    helper = LinkedTrafficMatchingListHelper(client, SiteContext("default", "site"))
    with pytest.raises((DiscoveryError, RemoteRequestError)):
        helper.build_update("expected", ["192.0.2.2"])
    assert client.request.call_count == 1


def test_unifi_linked_list_authentication_failure_is_not_hidden():
    client = Mock(config=Config())
    client.discover_network_prefix.return_value = "/proxy/network"
    client.request.side_effect = AuthenticationError("rejected")
    helper = LinkedTrafficMatchingListHelper(client, SiteContext("default", "site"))
    with pytest.raises(AuthenticationError):
        helper.get("expected")
    assert client.request.call_count == 1


@pytest.mark.parametrize("payload", [{"rows": [{}]}, {"rows": [{"name": None}]}, {"rows": [{"name": 123}]}])
def test_incomplete_opnsense_alias_row_cannot_mean_missing_alias(payload):
    client = OPNsenseClient(Config(opnsense_host="firewall.invalid"))
    with patch.object(client, "request", return_value=payload), pytest.raises(RemoteRequestError):
        client.search_alias("StopLiga")


@pytest.mark.parametrize("value", [None, "", "   "])
def test_opnsense_other_rules_can_have_no_description(value):
    client = OPNsenseClient(Config(opnsense_host="firewall.invalid"))
    row = {"description": "StopLiga", "uuid": "managed"}
    with patch.object(client, "request", return_value={"rows": [{}, {"description": value}, row]}):
        assert client.search_rule("stopliga") == row


def test_omada_spare_group_modified_during_sync_is_preserved():
    driver, client, _ = setup_driver()
    extra = group("g2", "StopLiga [002]")
    client.list_groups.side_effect = [[group(), extra], [group(), group("g2", "StopLiga [002]", "192.0.2.99")]]
    assert not sync(driver).changed
    client.delete_group.assert_not_called()


def test_omada_validates_all_candidates_before_deleting_any():
    driver, client, _ = setup_driver()
    extra = group("g2", "StopLiga [002]")
    other = group("g3", "StopLiga [003]")
    client.list_groups.side_effect = [[group(), extra, other], [group(), extra, dict(other, ipList=None)]]
    with pytest.raises(PartialUpdateError):
        sync(driver)
    client.delete_group.assert_not_called()


def test_omada_implicit_ip_group_type_still_requires_a_complete_inventory():
    driver, client, route = setup_driver()
    route.pop("destinationType")
    client.list_groups.return_value = []
    with pytest.raises(RemoteRequestError):
        sync(driver)
    client.create_group.assert_not_called()


@pytest.mark.parametrize("total", [False, 2, "2", "bad"])
def test_omada_one_shot_group_inventory_must_match_declared_total(total):
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    with patch.object(client, "request", return_value={"result": {"data": [group()], "totalRows": total}}):
        with pytest.raises(RemoteRequestError):
            client.list_groups("site")


def test_omada_sites_cannot_repeat_with_a_different_name():
    client = OmadaClient(Config(omada_base_url="https://controller.invalid"))
    pages = [{"result": {"totalRows": 2, "data": [{"siteId": "s", "name": name}]}} for name in ("a", "b")]
    with patch.object(client, "request", side_effect=pages), pytest.raises(RemoteRequestError):
        client.list_sites()


def test_omada_failure_does_not_forward_controller_text():
    with pytest.raises(RemoteRequestError) as caught:
        OmadaClient._raise_if_api_error({"errorCode": -1005, "msg": "private details"})
    assert "private details" not in str(caught.value)
    assert "-1005" in str(caught.value)


@pytest.mark.parametrize("auth", [True, False])
def test_omada_http_failures_do_not_log_the_response_body(auth):
    client = OmadaClient(Config(omada_base_url="https://controller.invalid", retries=1))
    response = HTTPError("https://controller.invalid", 403, "failure", {}, io.BytesIO(b"private information"))
    with (
        patch("stopliga.routers.omada.urllib.request.urlopen", side_effect=response),
        pytest.raises((RemoteRequestError, AuthenticationError)) as caught,
    ):
        if auth:
            client.authenticate()
        else:
            client.access_token = "dummy"
            client.request("GET", "/list")
    assert response.closed
    assert "HTTP 403" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize(
    "entry,match",
    [
        (" 192.0.2.1 ", True),
        ({"ip_or_subnet": "192.0.2.1", "value": "192.0.2.2"}, True),
        ({"ip_or_subnet": "192.0.2.2", "value": "192.0.2.1"}, False),
        ({"ip_or_subnet": None, "ipOrSubnet": " 192.0.2.1 "}, True),
        ({"ip": "192.0.2.1"}, True),
        ({"value": "192.0.2.1"}, True),
        (None, False),
        ({"ip_or_subnet": False}, False),
    ],
)
def test_unifi_fast_comparison_preserves_field_precedence_and_whitespace(entry, match):
    assert entries_match_desired_ips([entry], ["192.0.2.1"]) is match
