"""Exercise the API switch using independent simulated UniFi inventories."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest

from stopliga.config import build_parser, load_config
from stopliga.errors import DiscoveryError, HTTPStatusError
from stopliga.models import Config, FeedSnapshot, SiteContext
from stopliga.routers.unifi import direct_ip_entries
from stopliga.schedule import inactive_snapshot
from stopliga.service import StopLigaService
from stopliga.state import StateStore


ACTIVE = FeedSnapshot(True, True, ["192.0.2.1"], {}, 1, 1, 0, [], "ip", "status")
ROUTE = {
    "_id": "managed",
    "description": "StopLiga",
    "enabled": True,
    "network_id": "vpn",
    "ip_addresses": direct_ip_entries(ACTIVE.destinations),
}
APIS = {"v2": "v2-trafficroutes", "legacy": "legacy-rest-trafficroute"}


class Controller:
    def __init__(self, folder):
        self.config = Config(
            host="controller.invalid",
            api_key="test",
            state_file=folder / "state.json",
            bootstrap_guard_file=folder / "guard.json",
            lock_file=folder / "lock",
        )
        self.store = StateStore(self.config.state_file)
        self.routes = {"legacy": [], "v2": []}
        self.errors = {}
        self.calls = []

    def sync(self, mode, snapshot, **overrides):
        self.calls.clear()
        config = replace(self.config, unifi_route_backend=mode, **overrides)
        client = Mock(config=config)
        client.resolve_site_context.return_value = SiteContext(config.site, "site")
        client.discover_network_prefix.return_value = "/proxy/network"
        client.pick_default_vpn_network.return_value = {"_id": "vpn"}

        def request(method, url, **kwargs):
            if "/trafficroutes" in url:
                api = "v2"
            elif "/rest/trafficroute" in url:
                api = "legacy"
            else:
                raise AssertionError(url)
            self.calls.append((method, api))
            if api in self.errors:
                raise self.errors[api]
            if method == "GET":
                return {"data": deepcopy(self.routes[api])}
            assert method in ("POST", "PUT")
            client.before_write()
            key = self.routes[api][0]["_id"] if method == "PUT" else "new-route"
            self.routes[api] = [dict(deepcopy(kwargs["json_body"]), _id=key)]
            return {"data": deepcopy(self.routes[api])}

        client.request.side_effect = request
        with (
            patch("stopliga.routers.unifi.UniFiClient", return_value=client),
            patch("stopliga.service.load_feed_snapshot", return_value=snapshot),
        ):
            return StopLigaService(config).run_once()


@pytest.mark.parametrize("old,new", [("legacy", "v2"), ("v2", "legacy")])
@pytest.mark.parametrize("snapshot", [ACTIVE, inactive_snapshot()], ids=["active", "close"])
@pytest.mark.parametrize("hidden", [True, False], ids=["absent", "different-id"])
def test_switch_requires_the_original_route_even_after_a_retry(tmp_path, old, new, snapshot, hidden):
    controller = Controller(tmp_path)
    controller.routes[old] = [ROUTE]
    assert controller.sync("auto", ACTIVE).route_id == "managed"
    if not hidden:
        controller.routes[new] = [dict(ROUTE, _id="unrelated")]
    for _ in range(2):
        with pytest.raises(DiscoveryError, match="original route"):
            controller.sync(new, snapshot)
        assert controller.calls == [("GET", new)]
        state = controller.store.load()
        assert state["last_backend"] == APIS[old]
        assert state["last_route_id"] == "managed"
        assert not controller.store.healthcheck(900)[0]
    assert controller.sync(old, inactive_snapshot()).changed
    assert controller.routes[old][0]["enabled"] is False
    assert controller.store.healthcheck(900)[0]


@pytest.mark.parametrize("old,new", [("legacy", "v2"), ("v2", "legacy")])
def test_switch_accepts_same_identity_and_verifies_write_on_selected_api(tmp_path, old, new):
    controller = Controller(tmp_path)
    controller.routes[old] = [ROUTE]
    controller.sync("auto", ACTIVE)
    controller.routes[new] = [ROUTE]
    result = controller.sync(new, inactive_snapshot())
    assert result.changed and result.route_id == "managed"
    assert controller.calls == [("GET", new), ("PUT", new), ("GET", new)]
    assert controller.store.load()["last_backend"] == APIS[new]


@pytest.mark.parametrize("mode,other", [("v2", "legacy"), ("legacy", "v2")])
def test_first_install_and_readback_use_only_selected_api(tmp_path, mode, other):
    controller = Controller(tmp_path)
    controller.errors[other] = HTTPStatusError(500, "unavailable")
    assert controller.sync(mode, ACTIVE).created
    assert controller.calls == [("GET", mode), ("POST", mode), ("PUT", mode), ("GET", mode)]
    assert not controller.sync(mode, ACTIVE).changed
    assert controller.calls == [("GET", mode)]


def test_auto_and_forced_modes_handle_unsupported_api_differently(tmp_path):
    controller = Controller(tmp_path)
    controller.routes["legacy"] = [ROUTE]
    controller.errors["v2"] = HTTPStatusError(404, "unsupported")
    with pytest.raises(DiscoveryError, match="No supported"):
        controller.sync("v2", ACTIVE)
    assert controller.calls == [("GET", "v2")]
    assert controller.sync("auto", ACTIVE).route_id == "managed"
    assert controller.calls == [("GET", "v2"), ("GET", "legacy")]


def test_another_site_does_not_inherit_the_route_identity(tmp_path):
    controller = Controller(tmp_path)
    controller.routes["legacy"] = [ROUTE]
    controller.sync("legacy", ACTIVE)
    assert controller.sync("v2", ACTIVE, site="second").created


def test_toml_route_backend_and_environment_precedence(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[unifi]\nroute_backend = "legacy"\n')
    args = build_parser().parse_args(["--config", str(path)])
    env = {"UNIFI_HOST": "controller.invalid", "UNIFI_API_KEY": "test"}
    assert load_config(args, env).unifi_route_backend == "legacy"
    assert load_config(args, {**env, "STOPLIGA_UNIFI_ROUTE_BACKEND": "v2"}).unifi_route_backend == "v2"
