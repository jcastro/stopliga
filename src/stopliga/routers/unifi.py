"""UniFi local client, backend selection and route synchronization logic."""

from __future__ import annotations

from collections.abc import Callable

import http.cookiejar
import json
import logging
import re
import time
import urllib.error
import urllib.request
from typing import Any, Sequence

from ..errors import (
    AuthenticationError,
    ConfigError,
    DiscoveryError,
    DuplicateRouteError,
    HTTPStatusError,
    NetworkError,
    PartialUpdateError,
    RemoteRequestError,
    RouteNotFoundError,
    StopLigaError,
    UnsupportedRouteShapeError,
)
from ..logging_utils import log_event
from ..models import BootstrapPreview, Config, FeedSnapshot, SiteContext, SyncResult, UpdatePlan
from ..utils import (
    HTTP_TRANSPORT_ERRORS,
    IpTokenSortKey,
    canonicalize_ip_token_with_key,
    compact_json_bytes,
    controller_ssl_context,
    read_limited,
    shorten_json,
    sleep_with_backoff,
    sort_ip_tokens,
)
from .base import BeforeWrite, BootstrapGuardClearer, BootstrapGuardWriter, RouterDriver


MAC_RE = re.compile(r"^[0-9a-fA-F]{2}([:-]?[0-9a-fA-F]{2}){5}$")
SAFE_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
ALL_CLIENTS_TARGET = {"type": "ALL_CLIENTS"}
IP_VALUE_KEYS = ("ip_or_subnet", "ipOrSubnet", "ip", "value")
TOP_LEVEL_ROUTE_UPDATE_FIELDS = frozenset(
    {
        "name",
        "description",
        "desc",
        "enabled",
        "network_id",
        "next_hop",
        "matching_target",
        "kill_switch_enabled",
        "target_devices",
        "domains",
        "ip_addresses",
        "ip_ranges",
        "regions",
        "destinations",
        "trafficMatchingListId",
        "traffic_matching_list_id",
        "destinationTrafficMatchingListId",
        "destination_traffic_matching_list_id",
        "matchingListId",
    }
)
DESTINATION_UPDATE_FIELDS = frozenset(
    {
        "ip_addresses",
        "ips",
        "items",
        "trafficMatchingListId",
        "traffic_matching_list_id",
        "destinationTrafficMatchingListId",
        "destination_traffic_matching_list_id",
        "matchingListId",
    }
)
VPN_CLIENT_NETWORK_REQUIRED_URL = "https://github.com/jcastro/stopliga/blob/main/README.md#vpn-client-network-required"


class _ApplicationRejection(RemoteRequestError):
    """The UniFi API explicitly rejected a request."""


def _creation_rejected(exc: StopLigaError) -> bool:
    return isinstance(exc, _ApplicationRejection) or (
        isinstance(exc, HTTPStatusError) and exc.status_code in (400, 422)
    )


def extract_records(payload: Any) -> list[dict[str, Any]]:
    """Extract a list of dictionaries from common API response shapes."""

    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "results", "items", "sites"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def site_aliases(record: dict[str, Any]) -> set[str]:
    """Return a normalized set of site aliases that can be used for matching."""

    aliases: set[str] = set()
    for key in (
        "name",
        "desc",
        "description",
        "displayName",
        "internalReference",
        "internal_reference",
        "_id",
        "id",
        "site_id",
        "siteId",
        "hostId",
        "ipAddress",
        "hardwareId",
    ):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            aliases.add(value.strip().lower())
    meta = record.get("meta")
    if isinstance(meta, dict):
        for key in ("name", "desc", "description", "gatewayMac"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                aliases.add(value.strip().lower())
    reported_state = record.get("reportedState")
    if isinstance(reported_state, dict):
        for key in ("name", "hostName", "ipAddress"):
            value = reported_state.get(key)
            if isinstance(value, str) and value.strip():
                aliases.add(value.strip().lower())
    return aliases


def pick_site_internal_name(record: dict[str, Any]) -> str | None:
    """Pick the most likely UniFi Network internal site name."""

    for key in ("name", "internalReference", "internal_reference", "desc", "description"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    meta = record.get("meta")
    if isinstance(meta, dict):
        for key in ("name", "desc", "description"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def pick_site_id(record: dict[str, Any]) -> str | None:
    """Pick the most likely stable site identifier."""

    for key in ("siteId", "id", "site_id", "_id"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def find_records(records: Sequence[dict[str, Any]], target: str) -> list[dict[str, Any]]:
    target_lower = target.strip().lower()
    if not target_lower:
        return []
    return [record for record in records if target_lower in site_aliases(record)]


def select_record(records: Sequence[dict[str, Any]], target: str) -> dict[str, Any] | None:
    matches = find_records(records, target)
    if not matches:
        return None
    if len(matches) > 1:
        raise DiscoveryError(f"Ambiguous site identifier {target!r}; multiple records matched")
    return matches[0]


def match_record(records: Sequence[dict[str, Any]], aliases: set[str]) -> dict[str, Any] | None:
    for record in records:
        if aliases & site_aliases(record):
            return record
    return None


def route_label(route: dict[str, Any]) -> str:
    """Choose a human-readable route label for logs."""

    for key in ("name", "description", "desc", "_id", "id"):
        value = route.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "<unnamed>"


def route_id(route: dict[str, Any]) -> str:
    """Return the route identifier."""

    value = route.get("_id") or route.get("id")
    if not isinstance(value, str) or not value.strip():
        raise UnsupportedRouteShapeError("Route payload does not expose _id/id")
    return value.strip()


def find_matching_routes(routes: Sequence[dict[str, Any]], target_name: str) -> list[dict[str, Any]]:
    """Return all exact matches for the target route name."""

    target = target_name.strip().lower()
    matches: list[dict[str, Any]] = []
    for route in routes:
        for key in ("name", "description", "desc"):
            value = route.get(key)
            if isinstance(value, str) and value.strip().lower() == target:
                matches.append(route)
                break
    return matches


def normalize_ip_objects(entries: Sequence[Any]) -> list[str]:
    """Normalize a route payload list of strings or objects into canonical strings."""

    values: dict[str, IpTokenSortKey] = {}
    for entry in entries:
        raw_value = ip_entry_value(entry)
        if raw_value is not None:
            try:
                token, key = canonicalize_ip_token_with_key(raw_value)
            except ValueError as exc:
                raise UnsupportedRouteShapeError("Invalid IP in UniFi route") from exc
            values.setdefault(token, key)
            continue
        if isinstance(entry, dict):
            raise UnsupportedRouteShapeError(
                f"Unsupported IP object in route: {json.dumps(entry, ensure_ascii=True, sort_keys=True)}"
            )
        raise UnsupportedRouteShapeError(f"Unsupported IP entry type: {type(entry)!r}")
    return sorted(values, key=values.__getitem__)


def ip_entry_value(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in IP_VALUE_KEYS:
            value = entry.get(key)
            if isinstance(value, str):
                return value
    return None


def entries_match_desired_ips(entries: Sequence[Any], desired_ips: Sequence[str]) -> bool:
    if len(entries) != len(desired_ips):
        return False
    for entry, desired_ip in zip(entries, desired_ips, strict=True):
        # Most routes contain plain strings or the primary address field.
        # Fall back to the full field search for other controller versions.
        raw_value = entry.get(IP_VALUE_KEYS[0]) if isinstance(entry, dict) else entry
        if not isinstance(raw_value, str):
            raw_value = ip_entry_value(entry)
        if raw_value is None or raw_value.strip() != desired_ip:
            return False
    return True


def _copy_route_field(value: Any) -> Any:
    """Copy JSON containers only. Scalars are immutable and JSON cannot have cycles."""

    if isinstance(value, dict):
        return {key: _copy_route_field(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_route_field(item) for item in value]
    return value


def infer_common_item_fields(entries: Sequence[Any]) -> dict[str, Any]:
    """Infer shared object fields so updates preserve object shape where possible."""

    objects = (entry for entry in entries if isinstance(entry, dict))
    first = next(objects, None)
    if first is None:
        return {}
    shared = {key: value for key, value in first.items() if key not in IP_VALUE_KEYS}
    for entry in objects:
        if not shared:
            break
        for key in tuple(shared):
            if key not in entry or entry[key] != shared[key]:
                del shared[key]
    return _copy_route_field(shared)


def format_ip_version(example_value: Any, ip_token: str) -> str | None:
    """Format a version field in the same style as the existing payload."""

    if example_value is None:
        return None
    version = 6 if ":" in ip_token else 4
    example = str(example_value)
    if example not in {"IPv4", "IPv6", "IPV4", "IPV6", "v4", "v6", "V4", "V6", "4", "6"}:
        return None
    return f"{example[:-1]}{version}"


def build_ip_objects(desired: Sequence[str], existing_entries: Sequence[Any]) -> list[dict[str, Any]]:
    """Build object-style IP entries following the shape of the current payload."""

    extras = infer_common_item_fields(existing_entries)
    keys = {key for entry in existing_entries if isinstance(entry, dict) for key in entry}
    subnet_key = next((key for key in IP_VALUE_KEYS if key in keys), "ip_or_subnet")
    version_key = next((key for key in ("ip_version", "ipVersion") if key in keys), None)
    versions: dict[bool, str | None] = {}
    if version_key:
        example = next(e[version_key] for e in existing_entries if isinstance(e, dict) and version_key in e)
        versions = {False: format_ip_version(example, "0.0.0.0"), True: format_ip_version(example, "::")}
        extras.pop(version_key, None)

    built: list[dict[str, Any]] = []
    for token in desired:
        item = _copy_route_field(extras) if extras else {}
        item[subnet_key] = token
        if version_key and (version := versions[":" in token]) is not None:
            item[version_key] = version
        built.append(item)
    return built


def get_nested(payload: dict[str, Any], path: str) -> Any:
    """Read a dotted path from a dictionary."""

    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        if part not in current:
            return None
        current = current[part]
    return current


def set_nested(payload: dict[str, Any], path: str, value: Any, *, create_missing: bool) -> None:
    """Write a dotted path into a dictionary."""

    current: dict[str, Any] = payload
    parts = path.split(".")
    for part in parts[:-1]:
        next_value = current.get(part)
        if next_value is None:
            if not create_missing:
                raise UnsupportedRouteShapeError(f"Path {path!r} does not exist in route payload")
            current[part] = {}
            next_value = current[part]
        if not isinstance(next_value, dict):
            raise UnsupportedRouteShapeError(f"Path {path!r} cannot be set because {part!r} is not a dict")
        current = next_value
    current[parts[-1]] = value


def build_route_update_template(route_record: dict[str, Any], *, replacing: str | None = None) -> dict[str, Any]:
    """Build a minimal writable route payload from the current UniFi route record."""

    payload: dict[str, Any] = {}
    for key in TOP_LEVEL_ROUTE_UPDATE_FIELDS:
        if key in route_record and key != replacing:
            payload[key] = _copy_route_field(route_record[key])

    destination = route_record.get("destination")
    if isinstance(destination, dict):
        destination_payload = {
            key: _copy_route_field(value)
            for key, value in destination.items()
            if key in DESTINATION_UPDATE_FIELDS and f"destination.{key}" != replacing
        }
        if destination_payload:
            payload["destination"] = destination_payload
    return payload


def normalize_mac(value: str) -> str:
    """Normalize a MAC address to lower-case colon-separated form."""

    raw = value.strip().lower().replace("-", ":")
    compact = raw.replace(":", "")
    if not re.fullmatch(r"[0-9a-f]{12}", compact):
        raise ValueError(f"Invalid MAC address: {value!r}")
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2))


def direct_ip_entries(desired_ips: Sequence[str]) -> list[dict[str, Any]]:
    """Build the concrete ip_addresses shape used by UniFi traffic routes."""

    entries: list[dict[str, Any]] = []
    for token in desired_ips:
        entries.append(
            {
                "ip_or_subnet": token,
                "ip_version": "v6" if ":" in token else "v4",
                "ports": [],
                "port_ranges": [],
            }
        )
    return entries


def compute_destination_delta(current: Sequence[str], desired: Sequence[str]) -> tuple[list[str], list[str]]:
    """Return ordered added/removed IP deltas without repeated linear scans."""

    if current == desired:
        return [], []
    current_set = set(current)
    desired_set = set(desired)
    added = [token for token in desired if token not in current_set]
    removed = [token for token in current if token not in desired_set]
    return added, removed


class UniFiClient:
    """Stateful UniFi HTTP client for the local UniFi API."""

    def __init__(self, config: Config):
        self.config = config
        self.before_write: Callable[[], None] | None = None
        self.logger = logging.getLogger("stopliga.unifi")
        self.csrf_token: str | None = None
        self.network_prefix: str | None = None
        self.site_context: SiteContext | None = None
        self.auth_headers: dict[str, str] | None = None

        cookie_jar = http.cookiejar.CookieJar()
        context = controller_ssl_context(verify=config.unifi_verify_tls, ca_file=config.unifi_ca_file)
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cookie_jar),
            urllib.request.HTTPSHandler(context=context),
        )

    @property
    def base_url(self) -> str:
        if not self.config.host:
            raise ConfigError("host is required for local mode")
        host = self.config.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"https://{host}:{self.config.port}"

    def _build_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}{path}"

    def _update_csrf_token(self, headers: Any) -> None:
        token = None
        if headers is not None:
            token = headers.get("X-CSRF-Token") or headers.get("x-csrf-token")
        if token:
            self.csrf_token = token

    @staticmethod
    def _build_auth_headers(api_key: str | None) -> dict[str, str]:
        if not api_key:
            raise AuthenticationError("UNIFI_API_KEY is required")
        return {
            "Authorization": f"Bearer {api_key}",
            "X-API-Key": api_key,
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        expected_statuses: Sequence[int] = (200,),
        require_json: bool = True,
        retriable: bool | None = None,
    ) -> Any:
        """Perform an API request through the selected UniFi transport."""

        method_name = method.upper()
        if method_name not in SAFE_RETRY_METHODS and self.before_write is not None:
            self.before_write()
        body_bytes = None
        if self.auth_headers is None:
            self.auth_headers = self._build_auth_headers(self.config.api_key)
        headers = {"Accept": "application/json", **self.auth_headers}
        if json_body is not None:
            body_bytes = compact_json_bytes(json_body)
            headers["Content-Type"] = "application/json"
        if self.csrf_token:
            headers["X-CSRF-Token"] = self.csrf_token

        url = self._build_url(path)
        should_retry = method_name in SAFE_RETRY_METHODS and retriable is not False
        attempts = max(1, self.config.retries) if should_retry else 1
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            request = urllib.request.Request(url, data=body_bytes, headers=headers, method=method_name)
            try:
                with self.opener.open(request, timeout=self.config.request_timeout) as response:
                    self._update_csrf_token(response.headers)
                    try:
                        raw = read_limited(
                            response,
                            max_bytes=self.config.max_response_bytes,
                            content_length=response.headers.get("Content-Length") if method_name != "HEAD" else None,
                        )
                    except ValueError as exc:
                        raise RemoteRequestError(f"{method} {path} returned an oversized response: {exc}") from exc
                    text = raw.decode("utf-8", errors="replace")
                    if response.status not in expected_statuses:
                        raise RemoteRequestError(f"{method} {path} returned {response.status}: {text[:500]}")
                    if not text:
                        return None
                    if not require_json:
                        return text
                    try:
                        payload = json.loads(text)
                        meta = payload.get("meta") if isinstance(payload, dict) else None
                        if isinstance(meta, dict) and meta.get("rc") not in (None, "ok"):
                            raise _ApplicationRejection(f"{method} {path} returned an application-level error")
                        return payload
                    except (ValueError, RecursionError) as exc:
                        raise RemoteRequestError(f"{method} {path} returned invalid JSON: {text[:500]}") from exc
            except urllib.error.HTTPError as exc:
                try:
                    try:
                        error_bytes = read_limited(
                            exc,
                            max_bytes=min(self.config.max_response_bytes, 256 * 1024),
                            content_length=exc.headers.get("Content-Length") if exc.headers else None,
                        )
                    except ValueError:
                        body = "<oversized error response>"
                    except HTTP_TRANSPORT_ERRORS:
                        body = "<incomplete error response>"
                    else:
                        body = error_bytes.decode("utf-8", errors="replace")
                    self._update_csrf_token(exc.headers)
                    if exc.code == 404:
                        self.network_prefix = None
                        self.site_context = None
                    if exc.code in {401, 403}:
                        raise AuthenticationError(
                            f"Unauthorized for {method_name} {path}: check UNIFI_API_KEY"
                        ) from exc
                    if should_retry and exc.code in {429, 500, 502, 503, 504} and attempt < attempts:
                        log_event(
                            self.logger,
                            logging.WARNING,
                            "unifi_retry_http",
                            method=method,
                            path=path,
                            status=exc.code,
                            attempt=attempt,
                            retries=attempts,
                        )
                        sleep_with_backoff(attempt)
                        continue
                    raise HTTPStatusError(exc.code, f"{method_name} {path} returned {exc.code}: {body[:700]}") from exc
                finally:
                    exc.close()
            except HTTP_TRANSPORT_ERRORS as exc:
                last_error = exc
                if attempt < attempts:
                    log_event(
                        self.logger,
                        logging.WARNING,
                        "unifi_retry_network",
                        method=method,
                        path=path,
                        attempt=attempt,
                        retries=attempts,
                        error=exc,
                    )
                    sleep_with_backoff(attempt)
                    continue
                raise NetworkError(f"Network failure for {method} {path}: {exc}") from exc
        raise NetworkError(f"Network failure for {method} {path}: {last_error}")

    def authenticate(self) -> None:
        """Validate that an API key is available for local UniFi requests."""

        if not self.config.api_key:
            raise AuthenticationError("UNIFI_API_KEY is required")

    def discover_network_prefix(self) -> str:
        """Detect whether UniFi Network is exposed under /proxy/network or root."""

        if self.network_prefix is not None:
            return self.network_prefix
        auth_error: AuthenticationError | None = None
        for prefix in ("/proxy/network", ""):
            try:
                payload = self.request("GET", f"{prefix}/api/self/sites")
                if extract_records(payload):
                    self.network_prefix = prefix
                    log_event(self.logger, logging.INFO, "network_prefix_detected", prefix=prefix or "/")
                    return prefix
            except AuthenticationError as exc:
                auth_error = exc
            except StopLigaError:
                continue
        if auth_error is not None:
            raise auth_error
        raise DiscoveryError("Unable to detect UniFi Network API prefix")

    def get_network_sites(self) -> list[dict[str, Any]]:
        payload = self.request("GET", f"{self.discover_network_prefix()}/api/self/sites")
        records = extract_records(payload)
        if not records:
            raise DiscoveryError("UniFi did not return any sites")
        return records

    def get_official_sites(self) -> list[dict[str, Any]]:
        paths: list[str] = []
        prefix = self.discover_network_prefix()
        for candidate in (prefix, "/proxy/network", ""):
            for suffix in ("/integration/v1/sites", "/v1/sites"):
                path = f"{candidate}{suffix}"
                if path not in paths:
                    paths.append(path)
        for path in paths:
            try:
                payload = self.request("GET", path)
                records = extract_records(payload)
                if records:
                    return records
            except StopLigaError:
                continue
        return []

    def list_networks(self) -> list[dict[str, Any]]:
        """Return network definitions from the local controller."""

        prefix = self.discover_network_prefix()
        site_name = self.resolve_site_context().internal_name
        payload = self.request("GET", f"{prefix}/api/s/{site_name}/rest/networkconf")
        records = extract_records(payload)
        if not records:
            raise DiscoveryError("UniFi did not return any networks from rest/networkconf")
        return records

    def resolve_vpn_network(self, vpn_name: str) -> dict[str, Any]:
        """Resolve a VPN client network by exact name or ID."""

        target = vpn_name.strip().lower()
        networks = self.list_networks()
        matches = []
        for record in networks:
            if record.get("purpose") != "vpn-client":
                continue
            record_id = str(record.get("_id", "")).strip().lower()
            record_name = str(record.get("name", "")).strip().lower()
            if target in {record_id, record_name}:
                matches.append(record)
        if not matches:
            available = [record.get("name") for record in networks if record.get("purpose") == "vpn-client"]
            raise DiscoveryError(
                f"VPN client network {vpn_name!r} not found. Available VPNs: {', '.join(str(item) for item in available)}"
            )
        if len(matches) > 1:
            raise DiscoveryError(f"VPN client network {vpn_name!r} is ambiguous")
        return matches[0]

    def list_clients(self) -> list[dict[str, Any]]:
        """Return clients from the local controller."""

        prefix = self.discover_network_prefix()
        site_name = self.resolve_site_context().internal_name
        payload = self.request("GET", f"{prefix}/api/s/{site_name}/stat/sta")
        return extract_records(payload)

    def resolve_target_devices(self, targets: Sequence[str]) -> list[dict[str, Any]]:
        """Resolve a mixed list of client hostnames and MAC addresses."""

        clients = self.list_clients()
        by_alias: dict[str, list[dict[str, Any]]] = {}
        for client in clients:
            aliases = set()
            for key in ("hostname", "name", "display_name", "mac", "_id"):
                value = client.get(key)
                if isinstance(value, str) and value.strip():
                    aliases.add(value.strip().lower())
            for alias in aliases:
                by_alias.setdefault(alias, []).append(client)

        resolved_macs: list[str] = []
        for raw_target in targets:
            target = raw_target.strip()
            if not target:
                continue
            try:
                resolved_macs.append(normalize_mac(target))
                continue
            except ValueError:
                pass
            matches = by_alias.get(target.lower(), [])
            if not matches:
                raise DiscoveryError(f"Client target {target!r} was not found among current UniFi clients")
            if len(matches) > 1:
                raise DiscoveryError(f"Client target {target!r} is ambiguous; use MAC addresses instead")
            client_mac = matches[0].get("mac")
            if not isinstance(client_mac, str) or not client_mac:
                raise DiscoveryError(f"Client target {target!r} does not expose a MAC address")
            resolved_macs.append(normalize_mac(client_mac))

        unique = sorted(set(resolved_macs))
        return [{"client_mac": mac, "type": "CLIENT"} for mac in unique]

    def pick_default_vpn_network(self) -> dict[str, Any]:
        """Pick a deterministic VPN client network for bootstrap fallback."""

        candidates = [record for record in self.list_networks() if record.get("purpose") == "vpn-client"]
        if not candidates:
            raise DiscoveryError("No VPN client networks are available for automatic route creation")
        candidates.sort(key=lambda item: (str(item.get("name", "")).lower(), str(item.get("_id", "")).lower()))
        return candidates[0]

    def pick_default_target_device(self) -> dict[str, Any]:
        """Pick a deterministic client device for bootstrap fallback."""

        candidates: list[tuple[tuple[str, str], dict[str, Any]]] = []
        for client in self.list_clients():
            mac = client.get("mac")
            if not isinstance(mac, str) or not mac.strip():
                continue
            normalized = normalize_mac(mac)
            label = ""
            for key in ("hostname", "name", "display_name"):
                value = client.get(key)
                if isinstance(value, str) and value.strip():
                    label = value.strip().lower()
                    break
            candidates.append(((label, normalized), {"client_mac": normalized, "type": "CLIENT"}))
        if not candidates:
            raise DiscoveryError("No UniFi clients with MAC addresses are available for automatic route creation")
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def resolve_site_context(self) -> SiteContext:
        """Resolve the configured site across different UniFi API shapes."""

        if self.site_context is not None:
            return self.site_context

        network_sites = self.get_network_sites()
        official_sites = self.get_official_sites()
        network_record = select_record(network_sites, self.config.site)
        official_record = select_record(official_sites, self.config.site)

        if network_record is None and official_record is not None:
            network_record = match_record(network_sites, site_aliases(official_record))
        if official_record is None and network_record is not None:
            official_record = match_record(official_sites, site_aliases(network_record))
        if network_record is None and official_record is None:
            available = [pick_site_internal_name(site) or site.get("id") or site.get("_id") for site in network_sites]
            raise DiscoveryError(
                f"Unable to resolve site {self.config.site!r}. Visible sites: {', '.join(str(item) for item in available)}"
            )

        internal_name = (
            pick_site_internal_name(network_record or {})
            or pick_site_internal_name(official_record or {})
            or self.config.site
        )
        site_id = pick_site_id(official_record or {}) or pick_site_id(network_record or {})
        self.site_context = SiteContext(
            internal_name=internal_name,
            site_id=site_id,
            network_record=network_record,
            official_record=official_record,
        )
        log_event(self.logger, logging.INFO, "site_resolved", internal_name=internal_name, site_id=site_id)
        return self.site_context


class LinkedTrafficMatchingListHelper:
    """Read, update and verify linked traffic matching lists."""

    def __init__(self, client: UniFiClient, site_context: SiteContext):
        self.client = client
        self.site_context = site_context

    def _candidate_paths(self, list_id: str) -> list[str]:
        if not self.site_context.site_id:
            return []
        prefix = self.client.discover_network_prefix()
        return list(
            dict.fromkeys(
                [
                    f"{prefix}/integration/v1/sites/{self.site_context.site_id}/traffic-matching-lists/{list_id}",
                    f"{prefix}/v1/sites/{self.site_context.site_id}/traffic-matching-lists/{list_id}",
                ]
            )
        )

    def get(self, list_id: str) -> tuple[str, dict[str, Any]]:
        for path in self._candidate_paths(list_id):
            try:
                payload = self.client.request("GET", path)
            except AuthenticationError:
                raise
            except StopLigaError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                payload = payload["data"]
            if isinstance(payload, dict):
                for key in ("id", "_id"):
                    if key in payload and payload[key] != list_id:
                        raise DiscoveryError("UniFi returned a different linked traffic matching list")
                return path, payload
        raise DiscoveryError(f"Unable to read linked traffic matching list {list_id}")

    def build_update(
        self, list_id: str, desired_ips: Sequence[str]
    ) -> tuple[str, dict[str, Any] | None, list[str], list[str]]:
        endpoint, current = self.get(list_id)
        list_type = current.get("type")
        current_items = current.get("items")
        if list_type not in {"IPV4_ADDRESSES", "IPV6_ADDRESSES"}:
            raise UnsupportedRouteShapeError(
                f"Linked traffic matching list {list_id} has unsupported type {list_type!r}"
            )
        if not isinstance(current_items, list):
            raise UnsupportedRouteShapeError(f"Linked traffic matching list {list_id} does not expose items[]")
        expected_version = 4 if list_type == "IPV4_ADDRESSES" else 6
        desired_list = list(desired_ips)
        for token in desired_ips:
            token_version = 6 if ":" in token else 4
            if token_version != expected_version:
                raise UnsupportedRouteShapeError(
                    f"Linked traffic matching list {list_id} expects IPv{expected_version} entries but received {token!r}"
                )
        if current_items == desired_list or entries_match_desired_ips(current_items, desired_list):
            current_destinations = desired_list
        else:
            try:
                current_destinations = sort_ip_tokens(str(item) for item in current_items)
            except ValueError as exc:
                raise UnsupportedRouteShapeError(f"Linked list {list_id} contains an invalid IP") from exc
        changed_fields: list[str] = []
        if current_destinations != desired_list:
            changed_fields.append("linked_list.items")
        payload = (
            {
                "type": list_type,
                "name": current.get("name"),
                "items": desired_list,
            }
            if changed_fields
            else None
        )
        return endpoint, payload, current_destinations, changed_fields

    def verify(self, list_id: str, desired_ips: Sequence[str]) -> None:
        _, payload = self.get(list_id)
        items = payload.get("items")
        if not isinstance(items, list):
            raise RemoteRequestError(f"Linked list {list_id} no longer exposes items[] after update")
        if not desired_ips and items:
            raise RemoteRequestError(f"Linked list {list_id} was not restored to an empty list")
        try:
            current = sort_ip_tokens(str(item) for item in items)
        except ValueError as exc:
            raise RemoteRequestError(f"Linked list {list_id} contains an invalid IP") from exc
        if current != list(desired_ips):
            raise RemoteRequestError(f"Linked list {list_id} was not updated to the expected destinations")


class BaseRouteBackend:
    """Base class for concrete UniFi route backends."""

    backend_name = "base"
    update_method = "PUT"

    def __init__(self, client: UniFiClient, site_context: SiteContext):
        self.client = client
        self.site_context = site_context
        self.linked_lists = LinkedTrafficMatchingListHelper(client, site_context)

    def list_routes(self) -> tuple[str, list[dict[str, Any]]]:
        endpoint = self.collection_endpoint()
        payload = self.client.request("GET", endpoint)
        expected = payload.get("totalCount") if isinstance(payload, dict) else None
        if isinstance(payload, dict):
            payload = next(
                (payload[key] for key in ("data", "results", "items", "sites") if isinstance(payload.get(key), list)),
                None,
            )
        if not isinstance(payload, list) or any(not isinstance(record, dict) for record in payload):
            raise DiscoveryError(f"Endpoint {endpoint} returned an incomplete route inventory")
        if isinstance(expected, str) and expected.isascii() and expected.isdigit() and len(expected) <= 10:
            expected = int(expected)
        if expected is not None and (type(expected) is not int or expected != len(payload)):
            raise DiscoveryError(f"Endpoint {endpoint} returned an inconsistent route count")
        seen: set[str] = set()
        for record in payload:
            identifier = route_id(record)
            if identifier in seen:
                raise DuplicateRouteError("UniFi returned multiple routes with the same ID")
            seen.add(identifier)
        return endpoint, payload

    def collection_endpoint(self) -> str:
        raise NotImplementedError

    def find_route(self, target_name: str) -> tuple[str, dict[str, Any]]:
        endpoint, routes = self.list_routes()
        matches = find_matching_routes(routes, target_name)
        if not matches:
            raise RouteNotFoundError(f"Route {target_name!r} not found in backend {self.backend_name}")
        if len(matches) > 1:
            raise DuplicateRouteError(f"Route {target_name!r} matched multiple entries in backend {self.backend_name}")
        return endpoint, matches[0]

    def get_route(self, route_id_value: str) -> tuple[str, dict[str, Any]]:
        endpoint, routes = self.list_routes()
        matches = [route for route in routes if route_id(route) == route_id_value]
        if not matches:
            raise RouteNotFoundError(f"Route {route_id_value!r} disappeared from backend {self.backend_name}")
        return endpoint, matches[0]

    def route_update_path(self, endpoint: str, route_record: dict[str, Any]) -> str:
        return f"{endpoint}/{route_id(route_record)}"

    def create_route(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        endpoint = self.collection_endpoint()
        created = self.client.request("POST", endpoint, json_body=payload, expected_statuses=(200, 201))
        records = extract_records(created)
        if records:
            return endpoint, records[0]
        if isinstance(created, dict):
            data = created.get("data")
            if isinstance(data, dict):
                return endpoint, data
            try:
                route_id(created)
            except StopLigaError:
                pass
            else:
                return endpoint, created
        raise DiscoveryError(f"Create route on backend {self.backend_name} did not return the created route")

    def _detect_linked_list_id(self, route_record: dict[str, Any]) -> str | None:
        for key in (
            "trafficMatchingListId",
            "traffic_matching_list_id",
            "destinationTrafficMatchingListId",
            "destination_traffic_matching_list_id",
            "matchingListId",
        ):
            value = route_record.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        destination = route_record.get("destination")
        if isinstance(destination, dict):
            for key in (
                "trafficMatchingListId",
                "traffic_matching_list_id",
                "destinationTrafficMatchingListId",
                "destination_traffic_matching_list_id",
                "matchingListId",
            ):
                value = destination.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    def _resolve_destination_path(self, route_record: dict[str, Any], *, allow_missing: bool) -> str:
        override = self.client.config.destination_field
        if override != "auto":
            if override == "linked_list.items":
                if not self._detect_linked_list_id(route_record):
                    raise UnsupportedRouteShapeError(
                        "destination_field=linked_list.items but route has no linked list ID"
                    )
                return override
            if not allow_missing and get_nested(route_record, override) is None:
                raise UnsupportedRouteShapeError(
                    f"Configured destination field {override!r} is missing in route payload"
                )
            return override

        for path in (
            "ip_addresses",
            "destinations",
            "destination.ip_addresses",
            "destination.ips",
            "destination.items",
        ):
            if get_nested(route_record, path) is not None:
                return path
        if self._detect_linked_list_id(route_record):
            return "linked_list.items"
        raise UnsupportedRouteShapeError(
            f"Unable to identify an updatable destination field for route {route_label(route_record)!r}. "
            f"Available top-level fields: {', '.join(sorted(route_record.keys()))}"
        )

    def _build_destination_value(self, path: str, existing_entries: Sequence[Any], desired_ips: Sequence[str]) -> Any:
        if path.endswith("ip_addresses") or any(isinstance(item, dict) for item in existing_entries):
            return build_ip_objects(desired_ips, existing_entries)
        return list(desired_ips)

    def _build_route_payload_for_destinations(
        self,
        route_record: dict[str, Any],
        desired_ips: Sequence[str],
        *,
        allow_missing: bool,
    ) -> tuple[dict[str, Any] | None, list[str], list[str]]:
        path = self._resolve_destination_path(route_record, allow_missing=allow_missing)
        if path == "linked_list.items":
            return None, [], []

        existing_entries = get_nested(route_record, path)
        if existing_entries is None:
            existing_entries = []
        if not isinstance(existing_entries, list):
            raise UnsupportedRouteShapeError(f"Destination field {path!r} is not a list")

        desired_list = list(desired_ips)
        if entries_match_desired_ips(existing_entries, desired_list):
            return None, desired_list, []

        current_destinations = normalize_ip_objects(existing_entries)
        if current_destinations == desired_list:
            return None, current_destinations, []

        # Do not deep-copy the large list just to replace it on the next line.
        payload = build_route_update_template(route_record, replacing=path)
        desired_value = self._build_destination_value(path, existing_entries, desired_ips)
        set_nested(payload, path, desired_value, create_missing=True)
        if path == "ip_addresses" and "matching_target" in payload and not payload.get("matching_target"):
            payload["matching_target"] = "IP"
        return payload, current_destinations, [path]

    def build_plan(
        self, endpoint: str, route_record: dict[str, Any], desired_ips: Sequence[str], desired_enabled: bool
    ) -> UpdatePlan:
        destination_path = self._resolve_destination_path(route_record, allow_missing=False)
        current_enabled = route_record.get("enabled")
        if not isinstance(current_enabled, bool):
            raise UnsupportedRouteShapeError("Cannot safely roll back a route without a boolean enabled state")
        preserve_destinations = not desired_enabled and not desired_ips
        route_payload: dict[str, Any] | None = None
        current_destinations: list[str] = []
        route_changed_fields: list[str] = []
        preserved_count = None
        linked_list_id = None
        linked_list_endpoint = None
        linked_list_payload = None
        linked_list_current_destinations: list[str] = []
        linked_list_changed_fields: list[str] = []

        if destination_path == "linked_list.items":
            linked_list_id = self._detect_linked_list_id(route_record)
            if not linked_list_id:
                raise UnsupportedRouteShapeError("Route indicates linked_list.items but no linked list ID was found")
            if not preserve_destinations:
                (
                    linked_list_endpoint,
                    linked_list_payload,
                    linked_list_current_destinations,
                    linked_list_changed_fields,
                ) = self.linked_lists.build_update(linked_list_id, desired_ips)
                current_destinations = linked_list_current_destinations
        elif preserve_destinations:
            # There is no delta to compute. Only a real write needs a rollback snapshot.
            entries = get_nested(route_record, destination_path)
            if not isinstance(entries, list):
                raise UnsupportedRouteShapeError(f"Destination field {destination_path!r} is not a list")
            if current_enabled is False:
                preserved_count = len(entries)
            else:
                current_destinations = normalize_ip_objects(entries)
        else:
            route_payload, current_destinations, route_changed_fields = self._build_route_payload_for_destinations(
                route_record, desired_ips, allow_missing=False
            )

        if current_enabled != desired_enabled:
            if route_payload is None:
                route_payload = build_route_update_template(route_record)
            route_payload["enabled"] = desired_enabled
            route_changed_fields.append("enabled")
        if not route_changed_fields:
            route_payload = None

        return UpdatePlan(
            backend_name=self.backend_name,
            route_id=route_id(route_record),
            route_label=route_label(route_record),
            route_endpoint=self.route_update_path(endpoint, route_record),
            route_method=self.update_method,
            current_enabled=current_enabled,
            desired_enabled=desired_enabled,
            current_destinations=current_destinations,
            desired_destinations=list(desired_ips),
            route_payload=route_payload,
            route_changed_fields=route_changed_fields,
            linked_list_id=linked_list_id,
            linked_list_endpoint=linked_list_endpoint,
            linked_list_payload=linked_list_payload,
            linked_list_changed_fields=linked_list_changed_fields,
            linked_list_current_destinations=linked_list_current_destinations,
            # One independent, writable snapshot for rollback. Exclude read-only controller metadata.
            raw_route=build_route_update_template(route_record) if route_payload is not None else None,
            preserved_destination_count=preserved_count,
        )

    def verify(
        self,
        route_id_value: str,
        desired_ips: Sequence[str],
        desired_enabled: bool,
        *,
        verify_destinations: bool | None = None,
        expected_list_id: str | None = None,
    ) -> None:
        _, route_record = self.get_route(route_id_value)
        current_enabled = route_record.get("enabled")
        if not isinstance(current_enabled, bool) or current_enabled != desired_enabled:
            raise RemoteRequestError(f"Route {route_label(route_record)!r} did not keep enabled={desired_enabled}")

        if expected_list_id is not None and self._detect_linked_list_id(route_record) != expected_list_id:
            raise RemoteRequestError("Route did not keep its linked list identifier")
        if verify_destinations is None:
            verify_destinations = bool(desired_enabled or desired_ips)
        if not verify_destinations:
            return

        path = self._resolve_destination_path(route_record, allow_missing=False)
        if expected_list_id is not None and path != "linked_list.items":
            raise RemoteRequestError("Route stopped using the expected linked list")
        if path == "linked_list.items":
            linked_list_id = self._detect_linked_list_id(route_record)
            if not linked_list_id:
                raise RemoteRequestError("Linked list route lost its linked list identifier after update")
            self.linked_lists.verify(linked_list_id, desired_ips)
            return

        entries = get_nested(route_record, path)
        if not isinstance(entries, list):
            raise RemoteRequestError("Route no longer exposes a destination list")
        if not entries_match_desired_ips(entries, desired_ips) and normalize_ip_objects(entries) != list(desired_ips):
            raise RemoteRequestError(f"Route {route_label(route_record)!r} did not keep the expected destination list")


class V2TrafficRoutesBackend(BaseRouteBackend):
    """Modern trafficroutes backend."""

    backend_name = "v2-trafficroutes"

    def collection_endpoint(self) -> str:
        prefix = self.client.discover_network_prefix()
        return f"{prefix}/v2/api/site/{self.site_context.internal_name}/trafficroutes"


class LegacyTrafficRouteRestBackend(BaseRouteBackend):
    """Legacy trafficroute REST backend."""

    backend_name = "legacy-rest-trafficroute"

    def collection_endpoint(self) -> str:
        prefix = self.client.discover_network_prefix()
        return f"{prefix}/api/s/{self.site_context.internal_name}/rest/trafficroute"


def available_backends(client: UniFiClient, site_context: SiteContext) -> list[BaseRouteBackend]:
    backends: list[BaseRouteBackend] = []
    selected = client.config.unifi_route_backend
    if selected in ("auto", "v2"):
        backends.append(V2TrafficRoutesBackend(client, site_context))
    if selected in ("auto", "legacy"):
        backends.append(LegacyTrafficRouteRestBackend(client, site_context))
    return backends


def _discover_route(
    client: UniFiClient,
    site_context: SiteContext,
    route_name_value: str,
) -> tuple[BaseRouteBackend, str, dict[str, Any] | None]:
    """Use the first matching API or establish absence before allowing creation."""

    first_available: tuple[BaseRouteBackend, str] | None = None
    unsupported: list[str] = []
    for backend in available_backends(client, site_context):
        try:
            endpoint, routes = backend.list_routes()
        except AuthenticationError:
            raise
        except StopLigaError as exc:
            if isinstance(exc, HTTPStatusError) and exc.status_code in (404, 405, 501):
                unsupported.append(backend.backend_name)
                continue
            raise DiscoveryError(f"Unable to inspect routes through {backend.backend_name}: {exc}") from exc

        if first_available is None:
            first_available = (backend, endpoint)
        matches = find_matching_routes(routes, route_name_value)
        if len(matches) > 1:
            raise DuplicateRouteError(
                f"Route {route_name_value!r} matched multiple entries in backend {backend.backend_name}"
            )
        if matches:
            log_event(
                logging.getLogger("stopliga.route"),
                logging.DEBUG,
                "route_found",
                backend=backend.backend_name,
                endpoint=endpoint,
                route=route_name_value,
            )
            return backend, endpoint, matches[0]

    if first_available is None:
        raise DiscoveryError(f"No supported UniFi route API found: {', '.join(unsupported)}")
    return first_available[0], first_available[1], None


def choose_existing_route_backend(
    client: UniFiClient,
    site_context: SiteContext,
    route_name_value: str,
) -> tuple[BaseRouteBackend, str, dict[str, Any]]:
    """Find the backend containing the requested route."""

    backend, endpoint, route = _discover_route(client, site_context, route_name_value)
    if route is None:
        raise RouteNotFoundError(f"Unable to find route {route_name_value!r}")
    return backend, endpoint, route


def choose_create_backend(client: UniFiClient, site_context: SiteContext) -> BaseRouteBackend:
    """Find a backend whose collection endpoint can be used for bootstrap."""
    backend, _, _ = _discover_route(client, site_context, client.config.route_name)
    return backend


def build_direct_bootstrap_payload(
    *,
    route_name_value: str,
    desired_ips: Sequence[str],
    desired_enabled: bool,
    vpn_network_id: str,
    target_devices: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build a direct traffic route payload using the native shape observed on UniFi."""

    return {
        "description": route_name_value,
        "domains": [],
        "enabled": desired_enabled,
        "ip_addresses": direct_ip_entries(desired_ips),
        "ip_ranges": [],
        "kill_switch_enabled": False,
        "matching_target": "IP",
        "network_id": vpn_network_id,
        "next_hop": "",
        "regions": [],
        "target_devices": list(target_devices),
    }


def apply_plan(client: UniFiClient, backend: BaseRouteBackend, plan: UpdatePlan) -> None:
    """Apply a route update plan and verify the resulting state."""

    logger = logging.getLogger("stopliga.apply")
    operations: list[tuple[str, str, str, dict[str, Any]]] = []
    rollback_operations: dict[str, tuple[str, str, str, dict[str, Any]]] = {}

    if plan.route_payload and plan.linked_list_payload:
        if plan.current_enabled and not plan.desired_enabled:
            operations.append(("route", plan.route_method, plan.route_endpoint, plan.route_payload))
            operations.append(("linked_list", "PUT", plan.linked_list_endpoint or "", plan.linked_list_payload))
        else:
            operations.append(("linked_list", "PUT", plan.linked_list_endpoint or "", plan.linked_list_payload))
            operations.append(("route", plan.route_method, plan.route_endpoint, plan.route_payload))
    elif plan.linked_list_payload and plan.linked_list_endpoint:
        operations.append(("linked_list", "PUT", plan.linked_list_endpoint, plan.linked_list_payload))
    elif plan.route_payload:
        operations.append(("route", plan.route_method, plan.route_endpoint, plan.route_payload))

    if plan.raw_route and plan.route_payload:
        rollback_operations["route"] = ("route", plan.route_method, plan.route_endpoint, plan.raw_route)

    if plan.linked_list_payload and plan.linked_list_endpoint and plan.linked_list_id:
        rollback_operations["linked_list"] = (
            "linked_list",
            "PUT",
            plan.linked_list_endpoint,
            {
                "type": plan.linked_list_payload.get("type"),
                "name": plan.linked_list_payload.get("name"),
                "items": list(plan.linked_list_current_destinations),
            },
        )

    completed_steps: list[str] = []
    current_stage = "verify"
    try:
        for stage, method, endpoint, payload in operations:
            current_stage = stage
            if stage == "linked_list":
                log_event(logger, logging.INFO, "linked_list_updating", linked_list_id=plan.linked_list_id)
            else:
                log_event(
                    logger,
                    logging.INFO,
                    "route_updating",
                    route_id=plan.route_id,
                    backend=plan.backend_name,
                    method=method,
                )
            try:
                client.request(method, endpoint, json_body=payload, expected_statuses=(200, 201, 204))
            except NetworkError as exc:
                raise PartialUpdateError(
                    stage,
                    tuple(completed_steps + ["uncertain-write"]),
                    "UniFi write outcome is unknown; reconcile the remote object before retrying",
                ) from exc
            completed_steps.append(stage)
        current_stage = "verify"
        backend.verify(
            plan.route_id, plan.desired_destinations, plan.desired_enabled, expected_list_id=plan.linked_list_id
        )
    except StopLigaError as exc:
        if isinstance(exc, PartialUpdateError) and "uncertain-write" in exc.completed_stages:
            raise
        rollback_attempted = False
        rollback_completed = False
        rollback_error: str | None = None
        rollback_steps = [
            rollback_operations[stage] for stage in reversed(completed_steps) if stage in rollback_operations
        ]
        if rollback_steps:
            rollback_attempted = True
            try:
                for stage, method, endpoint, payload in rollback_steps:
                    log_event(
                        logger,
                        logging.WARNING,
                        "rollback_attempt",
                        stage=stage,
                        route_id=plan.route_id,
                        backend=plan.backend_name,
                    )
                    client.request(
                        method, endpoint, json_body=payload, expected_statuses=(200, 201, 204), retriable=False
                    )
                if plan.current_enabled is None:
                    raise RemoteRequestError("Cannot verify rollback without the original route state")
                # An empty original list must be empty again after a write. A linked
                # list preserved during a schedule close was never read or changed.
                backend.verify(
                    plan.route_id,
                    plan.current_destinations,
                    plan.current_enabled,
                    verify_destinations=plan.current_destination_count is not None,
                    expected_list_id=plan.linked_list_id,
                )
                rollback_completed = True
                log_event(
                    logger,
                    logging.WARNING,
                    "rollback_completed",
                    route_id=plan.route_id,
                    backend=plan.backend_name,
                    rolled_back_stages=",".join(reversed(completed_steps)),
                )
            except StopLigaError as rollback_exc:
                rollback_error = str(rollback_exc)
                log_event(
                    logger,
                    logging.ERROR,
                    "rollback_failed",
                    route_id=plan.route_id,
                    backend=plan.backend_name,
                    failed_stage=current_stage,
                    rollback_error=rollback_exc,
                )
        raise PartialUpdateError(
            current_stage,
            tuple(completed_steps),
            (
                f"Update failed at stage={current_stage} after completing steps={','.join(completed_steps) or 'none'}: {exc}. "
                f"rollback_attempted={rollback_attempted} rollback_completed={rollback_completed}"
                + (f" rollback_error={rollback_error}" if rollback_error else "")
            ),
            rollback_attempted=rollback_attempted,
            rollback_completed=rollback_completed,
            rollback_error=rollback_error,
        ) from exc


def summarize_plan(plan: UpdatePlan, feed_snapshot: FeedSnapshot) -> str:
    """Return a concise log summary for a route plan."""

    parts = [
        f"backend={plan.backend_name}",
        f"route={plan.route_label}",
        f"route_id={plan.route_id}",
        f"is_blocked={feed_snapshot.is_blocked}",
        f"enabled_current={plan.current_enabled}",
        f"enabled_desired={plan.desired_enabled}",
        f"feed_destinations={len(plan.desired_destinations)}",
        f"current_destinations={plan.current_destination_count}",
    ]
    if plan.route_changed_fields:
        parts.append("route_changes=" + ",".join(plan.route_changed_fields))
    if plan.linked_list_changed_fields:
        parts.append("linked_list_changes=" + ",".join(plan.linked_list_changed_fields))
    if not plan.has_changes:
        parts.append("status=noop")
    return " | ".join(parts)


def log_unsupported_shape(logger: logging.Logger, route_record: dict[str, Any]) -> None:
    """Emit a truncated route payload when the shape is not supported."""

    log_event(logger, logging.ERROR, "unsupported_route_shape", payload=shorten_json(route_record))


class UniFiRouterDriver(RouterDriver):
    """Router driver that keeps the existing UniFi behavior behind a stable interface."""

    router_type = "unifi"

    def __init__(self, config: Config):
        self.config = config
        self.logger = logging.getLogger("stopliga.service")
        self._client: UniFiClient | None = None
        self._client_started = 0.0

    @staticmethod
    def _string_tuple(payload: dict[str, object], key: str) -> tuple[str, ...]:
        value = payload.get(key)
        if not isinstance(value, list):
            return ()
        items: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                items.append(item.strip())
        return tuple(items)

    def _bootstrap_requires_manual_review(self, source: str | None) -> bool:
        return bool(source and (source == "auto-bootstrap-device-fallback" or source.endswith(":device-fallback")))

    @staticmethod
    def _bootstrap_uses_all_clients(source: str | None) -> bool:
        return bool(source and (source == "auto-bootstrap" or source.endswith(":all-clients")))

    def _route_target_macs(self, route_record: dict[str, object]) -> tuple[str, ...]:
        target_devices = route_record.get("target_devices")
        if not isinstance(target_devices, list):
            return ()
        if any(isinstance(item, dict) and item.get("type") == "ALL_CLIENTS" for item in target_devices):
            return ("__all_clients__",)
        macs: list[str] = []
        for item in target_devices:
            if isinstance(item, dict):
                client_mac = item.get("client_mac")
                if isinstance(client_mac, str) and client_mac.strip():
                    macs.append(client_mac.strip().lower())
        return tuple(sorted(set(macs)))

    def _is_pending_auto_bootstrap(self, route_record: dict[str, object], state: dict[str, object]) -> bool:
        if not self._bootstrap_requires_manual_review(str(state.get("bootstrap_source") or "")):
            return False
        route_network_id = route_record.get("network_id")
        if (
            not isinstance(route_network_id, str)
            or route_network_id.strip() != str(state.get("bootstrap_network_id", "")).strip()
        ):
            return False
        saved_macs = tuple(sorted(item.lower() for item in self._string_tuple(state, "bootstrap_target_macs")))
        return saved_macs == self._route_target_macs(route_record)

    def _build_result(
        self,
        *,
        plan: UpdatePlan,
        feed_snapshot: FeedSnapshot,
        created: bool,
        bootstrap_source: str | None,
        bootstrap_network_id: str | None,
        bootstrap_target_macs: tuple[str, ...],
        added_count: int,
        removed_count: int,
    ) -> SyncResult:
        return SyncResult(
            mode="local",
            route_name=self.config.route_name,
            route_id=plan.route_id,
            backend_name=plan.backend_name,
            changed=created or plan.has_changes,
            created=created,
            dry_run=self.config.dry_run,
            desired_enabled=plan.desired_enabled,
            current_enabled=plan.current_enabled,
            desired_destinations=len(plan.desired_destinations),
            current_destinations=plan.current_destination_count,
            invalid_entries=feed_snapshot.invalid_count,
            feed_hash=feed_snapshot.feed_hash,
            destinations_hash=feed_snapshot.destinations_hash,
            summary=summarize_plan(plan, feed_snapshot),
            is_blocked=feed_snapshot.is_blocked,
            added_destinations=added_count,
            removed_destinations=removed_count,
            bootstrap_source=bootstrap_source,
            bootstrap_network_id=bootstrap_network_id,
            bootstrap_target_macs=bootstrap_target_macs,
        )

    def _log_plan_details(self, *, plan: UpdatePlan, pending_manual_review: bool) -> tuple[int, int]:
        added, removed = (
            ([], [])
            if not plan.desired_enabled and not plan.desired_destinations
            else compute_destination_delta(plan.current_destinations, plan.desired_destinations)
        )

        log_event(
            self.logger,
            logging.DEBUG,
            "route_check",
            backend=plan.backend_name,
            route=plan.route_label,
            route_id=plan.route_id,
            pending_manual_review=pending_manual_review,
            current_enabled=plan.current_enabled,
            desired_enabled=plan.desired_enabled,
            current_destinations=plan.current_destination_count,
            desired_destinations=len(plan.desired_destinations),
            route_changed_fields=",".join(plan.route_changed_fields) if plan.route_changed_fields else "",
            linked_list_changed_fields=",".join(plan.linked_list_changed_fields)
            if plan.linked_list_changed_fields
            else "",
        )

        if added or removed:
            log_event(
                self.logger,
                logging.INFO,
                "route_ip_delta",
                route=plan.route_label,
                route_id=plan.route_id,
                added_count=len(added),
                removed_count=len(removed),
                added_sample=",".join(added[:5]),
                removed_sample=",".join(removed[:5]),
            )

        return len(added), len(removed)

    def _plan_route_update(
        self,
        *,
        backend: BaseRouteBackend,
        endpoint: str,
        route_record: dict[str, object],
        feed_snapshot: FeedSnapshot,
        previous_guard: dict[str, object],
        created: bool,
        bootstrap_source: str | None,
        bootstrap_network_id: str | None,
        bootstrap_target_macs: tuple[str, ...],
        client: UniFiClient,
    ) -> SyncResult:
        desired_enabled = feed_snapshot.desired_enabled
        pending_manual_review = self._bootstrap_requires_manual_review(
            bootstrap_source
        ) or self._is_pending_auto_bootstrap(route_record, previous_guard)
        if pending_manual_review:
            if desired_enabled:
                log_event(
                    self.logger,
                    logging.WARNING,
                    "route_incomplete",
                    route=self.config.route_name,
                    reason="auto_bootstrap_pending_manual_review",
                )
            desired_enabled = False
            if not bootstrap_source:
                bootstrap_source = str(previous_guard.get("bootstrap_source"))
                bootstrap_network_id = str(route_record.get("network_id") or "") or None
                bootstrap_target_macs = self._route_target_macs(route_record)

        try:
            plan = backend.build_plan(endpoint, route_record, feed_snapshot.destinations, desired_enabled)
        except UnsupportedRouteShapeError:
            if self.config.dump_payloads_on_error:
                log_unsupported_shape(self.logger, route_record)
            raise

        added_count, removed_count = self._log_plan_details(plan=plan, pending_manual_review=pending_manual_review)
        result = self._build_result(
            plan=plan,
            added_count=added_count,
            removed_count=removed_count,
            feed_snapshot=feed_snapshot,
            created=created,
            bootstrap_source=bootstrap_source,
            bootstrap_network_id=bootstrap_network_id,
            bootstrap_target_macs=bootstrap_target_macs,
        )
        log_event(
            self.logger,
            logging.INFO if plan.has_changes or self.config.dry_run else logging.DEBUG,
            "route_plan",
            route=plan.route_label,
            changed=plan.has_changes,
            dry_run=self.config.dry_run,
            desired_enabled=plan.desired_enabled,
            fields_changed=",".join(plan.route_changed_fields + plan.linked_list_changed_fields),
        )
        if not self.config.dry_run:
            if plan.has_changes:
                apply_plan(client, backend, plan)
            elif created:
                backend.verify(plan.route_id, plan.desired_destinations, plan.desired_enabled)
        return result

    def _bootstrap_route(
        self,
        client: UniFiClient,
        backend: BaseRouteBackend,
        desired_ips: list[str],
    ) -> BootstrapPreview:
        if self.config.vpn_name:
            vpn_network = client.resolve_vpn_network(self.config.vpn_name)
            if self.config.target_clients:
                target_devices = client.resolve_target_devices(self.config.target_clients)
                source = f"vpn:{self.config.vpn_name}:targets"
            else:
                target_devices = [ALL_CLIENTS_TARGET]
                source = f"vpn:{self.config.vpn_name}:all-clients"
            payload = build_direct_bootstrap_payload(
                route_name_value=self.config.route_name,
                desired_ips=desired_ips,
                desired_enabled=False,
                vpn_network_id=str(vpn_network.get("_id")),
                target_devices=target_devices,
            )
        else:
            try:
                vpn_network = client.pick_default_vpn_network()
            except DiscoveryError as exc:
                message = (
                    "No UniFi VPN client network was found. Create at least one UniFi VPN Client network "
                    f"and start StopLiga again. See {VPN_CLIENT_NETWORK_REQUIRED_URL}"
                )
                log_event(
                    self.logger,
                    logging.ERROR,
                    "vpn_client_network_missing",
                    docs_url=VPN_CLIENT_NETWORK_REQUIRED_URL,
                )
                raise DiscoveryError(message) from exc
            payload = build_direct_bootstrap_payload(
                route_name_value=self.config.route_name,
                desired_ips=desired_ips,
                desired_enabled=False,
                vpn_network_id=str(vpn_network.get("_id")),
                target_devices=[ALL_CLIENTS_TARGET],
            )
            source = "auto-bootstrap"
        return BootstrapPreview(backend_name=backend.backend_name, payload=payload, source=source)

    def sync(
        self,
        feed_snapshot: FeedSnapshot,
        previous_guard: dict[str, object],
        *,
        guard_writer: BootstrapGuardWriter,
        guard_clearer: BootstrapGuardClearer,
        before_write: BeforeWrite | None = None,
    ) -> SyncResult:
        if self._client is None or time.monotonic() - self._client_started > 3600:
            self._client = UniFiClient(self.config)
            self._client_started = time.monotonic()
        client = self._client
        client.before_write = before_write
        client.authenticate()
        site_context = client.resolve_site_context()
        created = False
        bootstrap_source: str | None = None
        bootstrap_network_id: str | None = None
        bootstrap_target_macs: tuple[str, ...] = ()

        backend, endpoint, route_record = _discover_route(client, site_context, self.config.route_name)
        # A forced API can have a different inventory. In that case neither a
        # successful no-op nor a new route would account for the original one.
        last_backend = previous_guard.get("last_backend")
        last_id = previous_guard.get("last_route_id")
        if (
            last_backend in (V2TrafficRoutesBackend.backend_name, LegacyTrafficRouteRestBackend.backend_name)
            and last_backend != backend.backend_name
            and isinstance(last_id, str)
            and last_id
            and (route_record is None or route_id(route_record) != last_id)
        ):
            raise DiscoveryError(
                f"UniFi route API changed from {last_backend} to {backend.backend_name}, "
                "but the original route could not be confirmed. Restore the previous API "
                "or verify the route on the controller before migrating."
            )
        if route_record is None:
            if not feed_snapshot.desired_enabled and not feed_snapshot.destinations:
                log_event(
                    self.logger,
                    logging.DEBUG,
                    "route_missing_noop",
                    route=self.config.route_name,
                    reason="no_active_destinations",
                    dry_run=self.config.dry_run,
                )
                return SyncResult(
                    mode="local",
                    route_name=self.config.route_name,
                    route_id=None,
                    backend_name="unifi",
                    changed=False,
                    created=False,
                    dry_run=self.config.dry_run,
                    desired_enabled=False,
                    current_enabled=None,
                    desired_destinations=0,
                    current_destinations=0,
                    invalid_entries=feed_snapshot.invalid_count,
                    feed_hash=feed_snapshot.feed_hash,
                    destinations_hash=feed_snapshot.destinations_hash,
                    summary="route missing; no active destinations",
                    is_blocked=feed_snapshot.is_blocked,
                )
            preview = self._bootstrap_route(client, backend, feed_snapshot.destinations)
            log_event(
                self.logger,
                logging.INFO,
                "route_bootstrap_prepared",
                backend=preview.backend_name,
                source=preview.source,
                dry_run=self.config.dry_run,
            )
            if self.config.dry_run:
                preview_enabled = (
                    preview.payload.get("enabled") if isinstance(preview.payload.get("enabled"), bool) else None
                )
                return SyncResult(
                    mode="local",
                    route_name=self.config.route_name,
                    route_id=None,
                    backend_name=preview.backend_name,
                    changed=True,
                    created=True,
                    dry_run=True,
                    desired_enabled=bool(preview_enabled),
                    current_enabled=None,
                    desired_destinations=len(feed_snapshot.destinations),
                    current_destinations=0,
                    invalid_entries=feed_snapshot.invalid_count,
                    feed_hash=feed_snapshot.feed_hash,
                    destinations_hash=feed_snapshot.destinations_hash,
                    summary=f"dry-run bootstrap via {preview.source}",
                    bootstrap_source=preview.source,
                    bootstrap_network_id=str(preview.payload.get("network_id") or "") or None,
                    bootstrap_target_macs=self._route_target_macs(preview.payload),
                )
            applied_preview = preview
            if self._bootstrap_uses_all_clients(preview.source):
                guard_writer(
                    preview.source,
                    str(preview.payload.get("network_id") or "") or None,
                    self._route_target_macs(preview.payload),
                )
            try:
                endpoint, route_record = backend.create_route(preview.payload)
            except (NetworkError, RemoteRequestError, DiscoveryError) as exc:
                if not _creation_rejected(exc):
                    raise PartialUpdateError(
                        "route-create",
                        ("uncertain-write",),
                        "UniFi creation was not explicitly rejected; refusing a second POST",
                    ) from exc
                if self._bootstrap_uses_all_clients(preview.source):
                    target_device = client.pick_default_target_device()
                    fallback_payload = dict(preview.payload)
                    fallback_payload["target_devices"] = [target_device]
                    if preview.source.startswith("vpn:"):
                        fallback_source = preview.source.removesuffix(":all-clients") + ":device-fallback"
                    else:
                        fallback_source = "auto-bootstrap-device-fallback"
                    log_event(
                        self.logger,
                        logging.WARNING,
                        "route_bootstrap_retry",
                        backend=preview.backend_name,
                        source=fallback_source,
                        reason="all_clients_target_rejected",
                    )
                    # Keep the single-device review guard even if the result of the POST is lost.
                    guard_writer(
                        fallback_source,
                        str(fallback_payload.get("network_id") or "") or None,
                        self._route_target_macs(fallback_payload),
                    )
                    try:
                        endpoint, route_record = backend.create_route(fallback_payload)
                    except (NetworkError, RemoteRequestError, DiscoveryError) as fallback_exc:
                        if not _creation_rejected(fallback_exc):
                            raise PartialUpdateError(
                                "route-create",
                                ("uncertain-write",),
                                "UniFi fallback creation outcome is unknown; reconcile before retrying",
                            ) from fallback_exc
                        guard_clearer()
                        raise RouteNotFoundError(
                            f"Route {self.config.route_name!r} not found and bootstrap failed. "
                            f"Primary error: {exc}. Fallback error: {fallback_exc}"
                        ) from fallback_exc
                    applied_preview = BootstrapPreview(
                        backend_name=preview.backend_name,
                        payload=fallback_payload,
                        source=fallback_source,
                    )
                else:
                    guard_clearer()
                    raise RouteNotFoundError(
                        f"Route {self.config.route_name!r} not found and bootstrap via {preview.source} failed: {exc}"
                    ) from exc
            created = True
            bootstrap_source = applied_preview.source
            bootstrap_network_id = str(applied_preview.payload.get("network_id") or "") or None
            bootstrap_target_macs = self._route_target_macs(applied_preview.payload)

        return self._plan_route_update(
            backend=backend,
            endpoint=endpoint,
            route_record=route_record,
            feed_snapshot=feed_snapshot,
            previous_guard=previous_guard,
            created=created,
            bootstrap_source=bootstrap_source,
            bootstrap_network_id=bootstrap_network_id,
            bootstrap_target_macs=bootstrap_target_macs,
            client=client,
        )
