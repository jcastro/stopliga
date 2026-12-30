# Changelog

## 0.1.38 — 2026-12-30

- Reduce processing time and peak memory for large Hayahora histories and TXT lists. Reuse validated addresses and avoid keeping a second copy of every TXT line.
- Speed up UniFi checks when routes are unchanged. Verify the identity of linked lists and keep the last verified route ID tied to its original site and route name if a feed download fails.
- Preserve the UniFi bootstrap guard when switching to Omada or OPNsense. Validate state, lock and guard paths and reject unsupported timeout values at startup.
- Merge Omada IPv4 ranges more efficiently. Reject incomplete inventories and malformed groups, verify route IDs after writes and recheck group contents and references before cleanup. Skip groups that were renamed, changed or claimed by another route.
- Reject incomplete OPNsense alias search results while allowing unrelated rules without descriptions.
- Reduce healthcheck startup overhead and keep private URL paths and Omada error bodies out of transport diagnostics. If you use Gotify, set its base URL without a query string or fragment. StopLiga appends `/message` automatically.

## 0.1.37 — 2026-12-25

- Stream compressed feeds within both download and decompression limits. Keep one timestamp per active destination during a sync while preserving ISP filtering, global block detection, invalid row counts and the lookback window. Reject malformed history before changing the router, including missing state changes, invalid timestamps and duplicate fields.
- Reduce memory and CPU when updating or disabling large UniFi routes. Keep a separate writable rollback snapshot, preserve IP field names and nested metadata, and reject incomplete inventories or ambiguous route states.
- Detect overlapping and incomplete Omada pages. Stop on invalid OPNsense search results, missing alias content or unusable identifiers.
- Reject conflicting state, lock and guard paths before locking. Limit state reads and writes, keep atomic replacement and write compact JSON. Reduce healthcheck startup overhead.
- Validate ports and numeric settings at startup. Retry controller CA failures on the next loop. Refuse redirects for all notification providers and keep failed status messages pending. If your notification URL redirects, configure the final delivery URL directly.
- Keep build tooling out of the application virtual environment on Alpine.

## 0.1.36 — 2026-12-20

- Add Spanish startup and block status notifications for Telegram, Gotify, ntfy and webhooks with `STOPLIGA_LANGUAGE=es`, `--language es` or `[notifications] language = "es"` in TOML. English remains the default. Structured webhook fields stay unchanged (#26).
- Allow forcing the UniFi traffic-route API with `STOPLIGA_UNIFI_ROUTE_BACKEND=auto|v2|legacy`. When changing APIs, verify the saved route ID before creating or modifying a route or reporting an inactive sync.

## 0.1.35 — 2026-12-12

- Stop before writing to the router if the saved state cannot be read. Preserve the journal and pending notification acknowledgements for recovery.
- Verify that UniFi rollbacks restore the original destinations, including empty lists. Keep uncertain changes pending for reconciliation.
- Disable UniFi routes without fetching a linked list or rebuilding unchanged destinations. Check that the route keeps its linked list.
- Count distinct operators per Cloudflare IP in Hayahora history. Discard other operators' destination rows while streaming a filtered feed, preserving global block detection and freshness checks.
- Require an explicit boolean route status from Omada both before an update and during verification.
- Validate feed ports at startup and handle unavailable or invalid custom feed CA files as recoverable download failures.
- Avoid rewriting state when every notification attempt fails. Keep undelivered notifications pending and persist successful acknowledgements.

## 0.1.34 — 2026-12-09

- Add a JSON webhook provider for Home Assistant, Node-RED and other automation tools. It sends startup and block-status events with every router backend, and supports bearer tokens, `_FILE` secrets and per-provider TLS settings.
- Acknowledge webhook delivery on a direct HTTP 2xx response. Refuse redirects, redact the webhook path and query in errors, and report malformed URLs, including IPv6 addresses, as configuration errors.
- Keep synchronization and the remaining notification providers running when a provider's CA file cannot be loaded.

## 0.1.33 — 2026-11-26

- Report stale and future feed timestamps separately. Include the feed timestamp and its age or clock offset, and show the configured age limit when the feed is stale.
- In loop mode, warn at the first stale check and at most once per hour until a sync succeeds. Intermittent network failures are reported immediately and preserve the stale-warning interval.

## 0.1.32 — 2026-11-20

- Retry incomplete HTTP downloads while keeping router writes with unknown outcomes pending for reconciliation.
- Require a usable UniFi route inventory before bootstrap. Recover manual review from saved state when the bootstrap guard is damaged and record the fallback guard before creating a single-device route.
- Record the scheduled closing update before sending it, including when notifications run past the closing time. Require an explicit rule state when verifying OPNsense changes.
- Use the resolved state path and age limit in the container healthcheck, including command-line overrides.
- Discard inactive feed entries during parsing while retaining freshness checks, operator filters and row counts. Show one summary for routine synchronization and keep the details at `DEBUG`.

## 0.1.31 — 2026-11-08

### Runtime and resources

- Switch the pinned Python 3.12 base from Debian Slim to Alpine for AMD64 and ARM64.
- Run as UID/GID 10001 by default so the included Compose works with all capabilities removed and a read-only filesystem. Preserve the existing data bind mount; document ownership preparation and upgrades.
- Remove pip, setuptools, wheel and bytecode from the build environment before copying it into the runtime image.
- Parse Hayahora history incrementally from the bounded download stream and retain the latest timestamped change per entry, with a bounded entry count. Negotiate gzip and bound both compressed and expanded responses.
- Reuse router clients and TLS contexts with bounded lifetimes; import only the selected backend. Use a minimal read-only container healthcheck.
- Wait for actual schedule transitions without increasing normal feed polling. Write a compact bootstrap guard only when it changes. Rotate Compose logs at 5 MiB × 3 files.

### Correctness and recovery

- Preserve UniFi fallback review requirements across repeated runs, previews and restarts. Refuse another bootstrap POST unless the first attempt was explicitly rejected.
- Persist intent before remote writes; fail health and stop further writes after an interrupted or uncertain operation. Verify completed rollback state.
- Restrict Omada group ownership to exact generated names; protect groups referenced by another route. Detect incomplete or repeated paginated inventories.
- Reject stale or future history against the current UTC clock, preserving the last remote state. Close scheduled routes even if fetching crosses a boundary or the feed fails at closing time or notifications delay the cycle.
- Authenticate Gotify with `X-Gotify-Key`. Persist pending transitions and acknowledgments separately per provider, retry failed providers after restart and preserve successful deliveries.
- Bound notification and controller error responses; normalize Omada timeouts, oversized responses and invalid encodings. Keep UniFi GET retries free of previous error bodies.
- Validate OPNsense application-level failures, reject duplicate alias/rule matches, read back changes and restore confirmed partial changes.
- Handle invalid state encoding and timestamps without uncontrolled exceptions. Fsync the state directory after atomic replacement.
- Honor explicit router selection over legacy environment aliases, reject non-finite timeouts and restore custom JSON/DNS/TXT feed compatibility.
- Disable routes consistently when filtered destinations are empty. Keep previews from rewriting applied state, bootstrap guards or notification acknowledgments.

### Validation

- Add behavioral regressions for the audit findings and run the full suite on Python 3.11, 3.12 and 3.13.
- Build and execute the actual Alpine Compose on AMD64 and ARM64, testing permissions, health, persistence, updates, stale-feed recovery, schedules, restart and shutdown against an isolated HTTPS controller.

### Upgrade

Keep `./data` and `bootstrap_guard.json`. Ensure the mounted folder and existing state files are writable by UID/GID 10001, or set `STOPLIGA_UID` / `STOPLIGA_GID` to their current owner. See the README upgrade instructions.
