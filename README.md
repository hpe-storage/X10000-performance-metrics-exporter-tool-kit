# X10k Performance Telemetry Dumper

A small, dependency-free Python 3 service that periodically copies recent metrics
from a remote X10K endpoint into a **local** VictoriaMetrics instance. It is
intended to run as a `systemd` service that starts on boot.

---

## 1. How it works

The service runs a single loop:

1. **Ensure a valid token.** On the first cycle it fetches an OAuth token from the
   `auth_url` using the `client_credentials` grant (HTTP basic auth with
   `client_id` / `client_secret`). The token is reused on subsequent cycles.
2. **Export a time window.** Every `dump_interval_seconds` (default **15s**) it
   `POST`s to the remote `export_url` with an `Authorization: Bearer <token>`
   header, requesting the last `window_seconds` (default **30s**) of data for the
   configured `match[]` series selector. The response is gzip-compressed.
3. **Write the dump to disk.** The gzip payload is saved to
   `dump_dir/export_<UTC-timestamp>.json.gz`.
4. **Import into local VictoriaMetrics.** The same gzip payload is `POST`ed to the
   local `import_url` with `Content-Encoding: gzip`. If the import endpoint requires
   credentials (for example VictoriaMetrics behind
   [vmauth](https://docs.victoriametrics.com/victoriametrics/vmauth/)), an
   `Authorization` header is added; see the `[local]` options.
5. **Sleep** for the remainder of the interval, then repeat.

An optional **backfill** can re-dump a longer window on a schedule to fill gaps
(see the `[backfill]` config section), and a **manual backfill tool** can dump an
arbitrary window on demand (see section 5).

### Token renewal

The token is renewed under exactly two conditions:

- **Age-based:** when it is older than `token_refresh_interval`
  (default **3300s / 55 min**). Checked at the start of every cycle.
- **Auth failure:** when an export returns HTTP **401** or **403**, the token is
  refreshed immediately and the export is retried once.

### Overlapping window (no gaps)

The dump window (30s) is intentionally larger than the interval (15s), so
consecutive dumps overlap. This guarantees no samples are missed if a cycle runs
slightly late. Because each sample falls inside `window_seconds ÷
dump_interval_seconds` successive windows (2× at the defaults, more if the window
is a larger multiple of the interval), it is exported and re-imported that many
times. The overlapping re-imports carry identical timestamps, which
VictoriaMetrics collapses per series during background merges (and hides at query
time), so the overlap does not permanently grow stored data.

### Failure handling

**Per-cycle errors (transient).** Each cycle is wrapped in a `try/except`; any
error (network, HTTP non-2xx, disk, token refresh, etc.) is logged with a full
traceback via `LOG.exception("Dump cycle failed")` and the loop continues on the
next interval. The service does **not** crash on transient failures — a bad
`export_url`/`import_url` response or a dead endpoint just logs the HTTP status
(plus a short body snippet) and retries next cycle, indefinitely. There is no
backoff or alerting; failures repeat every interval until the cause is fixed.

**Startup errors (fatal).** Anything that fails before/at startup — missing or
invalid `config.ini`, an unwritable `dump_dir` — is caught in `main()`, logged
with a traceback via `LOG.exception("Fatal error during startup")`, and the
process exits non-zero (`1`). Under systemd (`Restart=always`, `RestartSec=5`)
that becomes a 5-second restart loop rather than a silent stop.

**Where tracebacks land.** Errors are logged through the logging handlers, so
they appear in both stdout/journal and `log_file` (if set) — no need to redirect
stderr. The one exception is a `config.ini` load failure: since `log_file` is
read *from* that config, it isn't known yet, so those tracebacks go to
stdout/stderr (captured by the systemd journal) but not to the log file.

**Log-file failures never stop the service.** If `log_file`'s directory can't be
created or opened, the service warns and falls back to stdout/journal only.

**Shutdown is graceful.** `SIGINT`/`SIGTERM` (e.g. `systemctl stop`, which sends
`SIGTERM`) sets a stop flag; the loop finishes the current cycle, logs
`Received signal <n>; shutting down...` then `Dumper stopped.`, and exits. The
unit's `TimeoutStopSec=30` gives the in-flight cycle time to complete before
systemd escalates to `SIGKILL`.

---

## 2. Prerequisites

**Runtime**

- **Python 3.9+** (uses `HTTPResponse.status`). Standard library only — no `pip`
  packages required.
- Linux with `systemd` (for the service integration). It also runs standalone on
  any OS with Python 3.9+.

**Network / access**

- Reachability (DNS + firewall) to `auth_url`, `export_url`, and `import_url`.
- Valid OAuth client credentials accepted by `auth_url` via the
  `client_credentials` grant, returning JSON containing `access_token`.
- The `export_url` **path must be the x10k cluster management IP or DNS name**.
  (A 404 means the path is wrong, not an auth problem.)
- A running **local VictoriaMetrics** reachable at `import_url`
  (default `http://localhost:8428/api/v1/import`), directly or through vmauth.
  An import endpoint that requires credentials must be reached over `https://`.

**Filesystem permissions** (as the service user)

- Write access to `dump_dir` (created automatically if missing).
- Write access to the directory of `log_file` (default `/var/log/...`, which
  requires root or a pre-created writable path). If the log directory can't be
  created/opened, the service logs a warning and falls back to stdout/journal
  only — it does not fail to start.

---

## 3. Installation

Adjust paths to match your deployment. The examples assume the code lives at
`/core/victoria_metrics_importer/x10k_performance_telemetry_dumper/`.

### 3.1 Place the configuration

```bash
sudo mkdir -p /etc/x10k_performance_telemetry_dumper
sudo cp config.ini /etc/x10k_performance_telemetry_dumper/config.ini

# Edit endpoints and credentials for your environment
sudo nano /etc/x10k_performance_telemetry_dumper/config.ini

# Restrict access — the file may contain the client secret
sudo chown root:root /etc/x10k_performance_telemetry_dumper/config.ini
sudo chmod 600 /etc/x10k_performance_telemetry_dumper/config.ini
```

### 3.2 (Recommended) Keep secrets out of the config file

Instead of storing `client_id` / `client_secret` in `config.ini`, provide them via
environment variables. The script prefers `DUMPER_CLIENT_ID` /
`DUMPER_CLIENT_SECRET` over the file values.

```bash
sudo tee /etc/x10k_performance_telemetry_dumper/secrets.env >/dev/null <<'EOF'
DUMPER_CLIENT_ID=your-client-id
DUMPER_CLIENT_SECRET=your-client-secret
# Only if the import endpoint requires credentials (e.g. vmauth):
# DUMPER_IMPORT_USERNAME=your-import-user
# DUMPER_IMPORT_PASSWORD=your-import-password
# DUMPER_IMPORT_BEARER_TOKEN=your-import-token
EOF
sudo chmod 600 /etc/x10k_performance_telemetry_dumper/secrets.env
```

The optional import-endpoint credentials work the same way: `DUMPER_IMPORT_USERNAME`,
`DUMPER_IMPORT_PASSWORD` and `DUMPER_IMPORT_BEARER_TOKEN` take precedence over
`[local] username`, `password` and `bearer_token`.

Then reference it from the unit file (see below) with `EnvironmentFile=`.

### 3.3 Install the systemd unit

```bash
sudo cp x10k-performance-telemetry-dumper.service /etc/systemd/system/
```

Example unit (already provided in `x10k-performance-telemetry-dumper.service`):

```ini
[Unit]
Description=HPE Alletra Storage MP X10000 Performance Telemetry Dumper (periodic VictoriaMetrics export/import)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Uncomment to load DUMPER_CLIENT_ID / DUMPER_CLIENT_SECRET (and any DUMPER_IMPORT_* credentials) from a root-only file (see README 3.2).
# EnvironmentFile=/etc/x10k_performance_telemetry_dumper/secrets.env
ExecStart=/usr/bin/python3 /core/victoria_metrics_importer/x10k_performance_telemetry_dumper/asynchronous_dump.py --config /etc/x10k_performance_telemetry_dumper/config.ini
Restart=always
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

### 3.4 Enable and start

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now x10k-performance-telemetry-dumper
```

### 3.5 Verify

```bash
# Service state
systemctl status x10k-performance-telemetry-dumper

# Live logs (journal)
journalctl -u x10k-performance-telemetry-dumper -f

# Or the file logger, if log_file is set
tail -f /var/log/x10k_performance_telemetry_dumper.log

# Confirm dumps are being written
ls -lt /core/victoria_metrics_importer/local_dumps | head
```

### 3.6 Managing the service

```bash
sudo systemctl restart x10k-performance-telemetry-dumper   # apply config changes
sudo systemctl stop x10k-performance-telemetry-dumper
sudo systemctl disable x10k-performance-telemetry-dumper   # stop starting on boot
```

> Note: the service reads the config only at startup. Restart it after editing
> `config.ini`.

---

## 4. Running standalone (without systemd)

```bash
cd /core/victoria_metrics_importer/x10k_performance_telemetry_dumper

python3 asynchronous_dump.py --config ./config.ini
# or via env var:
DUMPER_CONFIG=./config.ini python3 asynchronous_dump.py
```

It runs in the foreground, logging to stdout (and to `log_file` if set). Press
`Ctrl+C` to stop gracefully. `python3 asynchronous_dump.py --help` lists the flags.

---

## 5. One-time manual backfill (`manual_export.py`)

`manual_export.py` performs a single on-demand export/import of a window you specify,
then exits. It reuses the same `config.ini` (endpoints, auth, `dump_dir`), so it
works whether or not the service is running.

```bash
cd /core/victoria_metrics_importer/x10k_performance_telemetry_dumper

python3 manual_export.py --duration 24h                 # last 24 hours
python3 manual_export.py -c ./config.ini -d 90m          # last 90 minutes
python3 manual_export.py -d 3600                          # bare number = seconds
```

- `--duration` / `-d` accepts `Ns`, `Nm`, `Nh`, `Nd`, or a plain integer (seconds).
- `--config` / `-c` defaults to `/etc/x10k_performance_telemetry_dumper/config.ini`.
- Dumps are written as `manual-export_<UTC>.json.gz` in `dump_dir` and imported
  into the local VictoriaMetrics. The token is fetched (and retried once on a
  401/403) exactly like the service.

> The same storage note as the scheduled backfill applies: re-importing an
> overlapping window creates transient extra on-disk parts, but VictoriaMetrics
> collapses identical-timestamp samples per series during background merges, so it
> does not permanently multiply stored data.

---

## 6. Configuration reference (`config.ini`)

The config path is resolved in this order: `--config` argument →
`DUMPER_CONFIG` environment variable → `/etc/x10k_performance_telemetry_dumper/config.ini`.

Boolean values accept `true/false`, `yes/no`, `on/off`, `1/0`.

> **Before first run,** replace the placeholder values shipped in `config.ini`:
> `export_url`, `auth_url`, `client_id`, and `client_secret`. Every other option
> ships with a working default you can keep or tune.

### `[general]`

| Option | Default | Description |
| --- | --- | --- |
| `dump_dir` | `/core/victoria_metrics_importer/local_dumps` | Directory where each export is written as `export_<UTC>.json.gz`. Created if missing. |
| `dump_interval_seconds` | `15` | Seconds between dump cycles. |
| `window_seconds` | `30` | How much data each dump covers (`end = now`, `start = now - window`). Keep ≥ interval to avoid gaps. |
| `log_file` | `/var/log/x10k_performance_telemetry_dumper.log` | Path to a log file. Empty → log to stdout/journal only. Parent directory must be writable; if it can't be opened the service warns and falls back to stdout. |
| `delete_after_import` | `false` | If true, delete each dump file immediately after a successful import (overrides `keep_last_dumps`). If false, files accumulate (~5,760/day at 15s) unless `keep_last_dumps` is set. |
| `keep_last_dumps` | `100` | Rolling retention: keep only the newest N dump files, deleting the oldest as new ones roll in. `0` = keep everything. Ignored when `delete_after_import = true`. Keeps the newest 100 dumps on disk to cross-reference against the imported data. |

### `[backfill]` — optional gap-filling (enabled by default)

On top of the frequent short dumps, periodically re-dump a longer window so any
samples missed by a failed or late cycle get filled in. On startup it runs one
backfill on the first cycle, then every `interval_seconds`.

> **Storage note:** enabling backfill adds redundant intermediate dump files and
> import bandwidth. The amplification is **not a fixed 2×** — each sample is
> re-imported roughly `window_seconds ÷ interval_seconds` times *per loop*, and
> the backfill loop stacks on top of the main loop. Every sample is therefore
> re-imported about `(main.window ÷ main.interval) + (backfill.window ÷ backfill.interval)`
> times. With the shipped config (main `30/15` + backfill `7200/3600`)
> that is 2 + 2 = **4×** — the backfill window (7200s) is 2× its own interval
> (3600s), on top of the main loop's own 2×. It does **not** permanently multiply
> storage in VictoriaMetrics — the re-imports carry identical timestamps, which VM
> collapses per series during background merges (and hides at query time). The
> overlap only creates transient extra on-disk parts until the next merge, so the
> peak factor also depends on how fast merges run.
>
> **Required VM setting:** this collapsing only happens when deduplication is
> enabled. Start VictoriaMetrics (or `vmstorage` in a cluster) with
> `-dedup.minScrapeInterval=1s`. VM then keeps a single sample per series per
> interval, discarding the overlapping duplicates. Without this flag the redundant
> samples are retained and storage does grow.
>
> **Why `1s`:** the overlap duplicates are re-imported with *identical* epoch
> timestamps, so they collapse at **any** positive dedup interval — you never need
> to raise the interval to catch them. But `-dedup.minScrapeInterval` is a
> **global** setting that also drops *distinct* samples falling inside the same
> interval, so a value larger than a series' real resolution permanently
> downsamples it. Setting it to `1s` is at or below every source rate you ingest
> (1s, 15s, 1m, 5m, …), so no real sample is ever lost while every exact-timestamp
> re-dump duplicate is still collapsed. Only raise it if you deliberately want
> downsampling, or for HA scrapers whose duplicate samples land on *jittered*
> (non-identical) timestamps — neither applies here.

| Option | Default | Description |
| --- | --- | --- |
| `enabled` | `true` | Turn the periodic backfill dump on/off. |
| `interval_seconds` | `3600` | How often to run a backfill dump (every 1 hour). |
| `window_seconds` | `7200` | How much data each backfill dump covers (last 2 hours). |

### `[source]` — remote export endpoint

| Option | Default | Description |
| --- | --- | --- |
| `export_url` | `https://<host>:443/api/v1/export` *(placeholder — replace)* | Full URL of the remote `.../api/v1/export` endpoint (host/IP + tenant path as needed). |
| `match` | `{__name__!=""}` | Prometheus series selector passed as `match[]`. Default = all series. |
| `verify_tls` | `false` | `true` = validate the server certificate against the system CA store. |
| `use_proxy` | `false` | `false` = ignore `HTTP(S)_PROXY` env vars for this request. `true` = honor them. |
| `timeout_seconds` | `60` | Per-request timeout for the export. |

### `[local]` — local import endpoint

| Option | Default | Description |
| --- | --- | --- |
| `import_url` | `http://localhost:8428/api/v1/import` | Full URL of the local VictoriaMetrics `.../api/v1/import` endpoint. |
| `verify_tls` | `false` | TLS verification for the import request (usually plain HTTP to localhost). |
| `use_proxy` | `false` | Whether to honor proxy env vars for the import request. |
| `timeout_seconds` | `60` | Per-request timeout for the import. |
| `username` | *(empty)* | Optional. Username for HTTP basic auth on the import endpoint (e.g. a vmauth user). The `DUMPER_IMPORT_USERNAME` env var wins. |
| `password` | *(empty)* | Optional. Password for `username`. The `DUMPER_IMPORT_PASSWORD` env var wins. |
| `bearer_token` | *(empty)* | Optional. Sent as `Authorization: Bearer <token>`. Use instead of `username`/`password`, not together. The `DUMPER_IMPORT_BEARER_TOKEN` env var wins. |

When any import credential is set, `import_url` must start with `https://`; the
service refuses to start otherwise. `verify_tls` still controls whether the server
certificate is checked. Credential values are read literally, so a `%` needs no
escaping. Do not put credentials in the URL itself (`https://user:pass@host/...`);
that is rejected at startup. Redirects from the import endpoint are not followed, so
`import_url` must point at the final endpoint.

### `[auth]` — OAuth token

| Option | Default | Description |
| --- | --- | --- |
| `auth_url` | `https://<host>:443/oauth/token` *(placeholder — replace)* | OAuth token endpoint (`client_credentials` grant, HTTP basic auth). |
| `client_id` | *(placeholder — replace)* | OAuth client ID. Can instead be supplied via the `DUMPER_CLIENT_ID` env var (env wins). |
| `client_secret` | *(placeholder — replace)* | OAuth client secret. Can instead be supplied via the `DUMPER_CLIENT_SECRET` env var (env wins). |
| `token_refresh_interval` | `3300` | Renew the token when it is older than this many seconds (55 min, refreshing 5 min before a typical 1-hour token lifetime). |
| `verify_tls` | `false` | TLS verification for the token request. Recommended `true` here — the client secret travels on this connection. |
| `use_proxy` | `false` | Whether to honor proxy env vars for the token request. |
| `timeout_seconds` | `30` | Per-request timeout for the token fetch. |

---

## 7. Security notes

- **Protect credentials.** Prefer `DUMPER_CLIENT_ID` / `DUMPER_CLIENT_SECRET` via a
  root-only `EnvironmentFile` (section 3.2). If you keep them in `config.ini`, set
  `chmod 600` and **do not commit the file** to version control. If a secret was
  ever committed/pushed, rotate it.
- **Enable TLS verification** on `[auth]` and `[source]` where feasible
  (`verify_tls = true`). With an internal CA, add it to the system trust store
  (`update-ca-certificates`) so verification succeeds. Connect by the DNS name in
  the certificate (not a bare IP) so hostname checks pass.
- The `[local]` endpoint is typically `http://localhost:8428`, so TLS does not
  apply there. If it requires credentials (e.g. vmauth), it must be `https://`, and
  the credentials are best supplied through the `DUMPER_IMPORT_*` environment
  variables (section 3.2) rather than `config.ini`.

---

## 8. Troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `export returned HTTP 404` | Wrong `export_url` path. Single-node uses `/api/v1/export`; cluster uses `/select/<accountID>/prometheus/api/v1/export`. |
| `export returned HTTP 401/403` | Token rejected. The service auto-refreshes and retries once; if it persists, check `client_id`/`client_secret` and the `auth_url`. |
| `Token endpoint returned HTTP ...` | Bad credentials, wrong `auth_url`, or the grant type isn't accepted. |
| `CERTIFICATE_VERIFY_FAILED` | `verify_tls = true` but the CA isn't trusted, or you're connecting by IP not the cert's hostname. Add the CA or use the DNS name. |
| Can't write the log file | The `log_file` directory isn't writable by the service user. The service logs a warning and falls back to stdout/journal only; point `log_file` elsewhere or fix permissions to restore file logging. |
| Disk filling up | `delete_after_import = false` and `keep_last_dumps = 0` keeps every dump. Set `keep_last_dumps` to a rolling limit, set `delete_after_import = true`, or add external cleanup for `dump_dir`. |
| `import returned HTTP ...` | Local VictoriaMetrics not running/reachable at `import_url`, or payload rejected. |
| `Import endpoint requires credentials (HTTP 401/403)` | The endpoint (e.g. vmauth) needs authentication. Set `[local] username`/`password` or `bearer_token`, or the `DUMPER_IMPORT_*` env vars. |
| `Import endpoint rejected the credentials (HTTP 401/403)` | The configured import credentials don't match a vmauth user. Check `username`/`password` or `bearer_token`. |
| `Import endpoint redirected (HTTP 3xx)` | Redirects are not followed. Set `import_url` to the final URL (scheme, host, port and path). |
| Startup: `[local] import_url must use https://...` | Import credentials are configured but `import_url` is not `https://`. Use the endpoint's `https://` URL. |
| Startup: `[local] import_url must not contain credentials...` | Remove `user:pass@` from `import_url` and use `[local] username`/`password` or `bearer_token` instead. |
