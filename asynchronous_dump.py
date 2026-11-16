#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright Hewlett Packard Enterprise Development LP
# SPDX-License-Identifier: MIT
"""Periodic performance telemetry dumper (exporter/importer) for HPE Alletra Storage MP X10000.

Every `dump_interval_seconds` (default 15s) this service exports the last
`window_seconds` (default 30s) of metrics from a remote VictoriaMetrics/Prometheus
endpoint and imports them into a local VictoriaMetrics instance.

An OAuth bearer token authenticates against the remote endpoint. The token is
renewed when either of these is true:
  1. It has not been renewed within `token_refresh_interval` (default 3300s).
  2. A dump request fails to authenticate (HTTP 401/403).

The local import endpoint can optionally require credentials (for example
VictoriaMetrics behind vmauth): HTTP basic auth or a bearer token, sent over
https only.

Designed to be run as a systemd service. Uses only the Python standard library.
"""

import argparse
import base64
import configparser
import glob
import gzip
import json
import logging
import os
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

LOG = logging.getLogger("dumper")

DEFAULT_CONFIG_PATH = "/etc/x10k_performance_telemetry_dumper/config.ini"


class AuthError(Exception):
    """Raised when the remote endpoint rejects the bearer token."""


# ── Config ──────────────────────────────────────────────────────────────────

def load_config(path):
    """Read the INI file into a flat dict of typed values."""
    parser = configparser.ConfigParser()
    if not parser.read(path):
        raise FileNotFoundError(f"Config file not found or unreadable: {path}")

    def get(section, option, default=None, required=False):
        if parser.has_option(section, option):
            return parser.get(section, option).strip()
        if required:
            raise KeyError(f"Missing required config option [{section}] {option}")
        return default

    def get_int(section, option, default):
        raw = get(section, option)
        return int(raw) if raw not in (None, "") else default

    def get_bool(section, option, default):
        raw = get(section, option)
        if raw in (None, ""):
            return default
        return raw.strip().lower() in ("1", "true", "yes", "on")

    def secret(env_var, section, option):
        """Prefer an environment variable over the config file for a credential."""
        return os.environ.get(env_var) or get(section, option, required=True)

    def optional_secret(env_var, section, option):
        """Optional credential: env var wins; file value read literally (no % interpolation)."""
        value = os.environ.get(env_var)
        if value:
            return value
        if parser.has_option(section, option):
            return parser.get(section, option, raw=True).strip()
        return ""

    config = {
        "path": path,
        # general
        "dump_dir": get("general", "dump_dir", required=True),
        "dump_interval": get_int("general", "dump_interval_seconds", 15),
        "window_seconds": get_int("general", "window_seconds", 30),
        "log_file": get("general", "log_file", default=""),
        "delete_after_import": get_bool("general", "delete_after_import", False),
        "keep_last_dumps": get_int("general", "keep_last_dumps", 0),
        # backfill (optional): periodically re-dump a longer window to fill gaps
        "backfill_enabled": get_bool("backfill", "enabled", False),
        "backfill_interval": get_int("backfill", "interval_seconds", 3600),
        "backfill_window": get_int("backfill", "window_seconds", 3600),
        # source
        "export_url": get("source", "export_url", required=True),
        "match": get("source", "match", default='{__name__!=""}'),
        "source_verify_tls": get_bool("source", "verify_tls", False),
        "source_use_proxy": get_bool("source", "use_proxy", False),
        "source_timeout": get_int("source", "timeout_seconds", 60),
        # local
        "import_url": get("local", "import_url", required=True),
        "local_verify_tls": get_bool("local", "verify_tls", False),
        "local_use_proxy": get_bool("local", "use_proxy", False),
        "local_timeout": get_int("local", "timeout_seconds", 60),
        # optional import credentials (env: DUMPER_IMPORT_USERNAME / DUMPER_IMPORT_PASSWORD /
        # DUMPER_IMPORT_BEARER_TOKEN)
        "import_username": optional_secret("DUMPER_IMPORT_USERNAME", "local", "username"),
        "import_password": optional_secret("DUMPER_IMPORT_PASSWORD", "local", "password"),
        "import_bearer_token": optional_secret(
            "DUMPER_IMPORT_BEARER_TOKEN", "local", "bearer_token"
        ),
        # auth (secrets may come from env: DUMPER_CLIENT_ID / DUMPER_CLIENT_SECRET)
        "auth_url": get("auth", "auth_url", required=True),
        "client_id": secret("DUMPER_CLIENT_ID", "auth", "client_id"),
        "client_secret": secret("DUMPER_CLIENT_SECRET", "auth", "client_secret"),
        "token_refresh_interval": get_int("auth", "token_refresh_interval", 3600),
        "auth_verify_tls": get_bool("auth", "verify_tls", False),
        "auth_use_proxy": get_bool("auth", "use_proxy", False),
        "auth_timeout": get_int("auth", "timeout_seconds", 60),
    }
    check_import_auth(config)
    return config


def check_import_auth(config):
    """Reject unsafe or ambiguous import-endpoint credential settings.

    Error messages name the setting but never include its value.
    """
    parts = urllib.parse.urlsplit(config["import_url"])
    if "@" in parts.netloc:
        raise ValueError(
            "[local] import_url must not contain credentials; use [local] username/password "
            "or bearer_token (or the DUMPER_IMPORT_* environment variables) instead."
        )
    user = config["import_username"]
    password = config["import_password"]
    token = config["import_bearer_token"]
    if token and (user or password):
        raise ValueError("[local] set either bearer_token or username/password, not both.")
    if password and not user:
        raise ValueError("[local] password is set but username is empty.")
    if (user or token) and parts.scheme.lower() != "https":
        raise ValueError(
            "[local] import_url must use https:// when import credentials are configured."
        )


# ── HTTP helpers ────────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses to the caller instead of following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_opener(verify_tls, use_proxy, follow_redirects=True):
    """Build a urllib opener honouring TLS-verify, proxy and redirect preferences."""
    handlers = []
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))  # disable all proxies
    if not follow_redirects:
        handlers.append(_NoRedirect())
    ctx = ssl.create_default_context()
    if not verify_tls:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


def http_request(opener, url, method="GET", headers=None, data=None, timeout=60):
    """Perform an HTTP request. Returns (status, response_bytes).

    Non-2xx responses are returned rather than raised; URLError propagates so the
    caller can treat it as a transient failure.
    """
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return exc.code, body


def basic_auth_header(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


# ── Token management ────────────────────────────────────────────────────────

def new_token_state():
    """State carried between cycles: the current token and when it was fetched."""
    return {"token": None, "last_refresh": 0.0}


def refresh_token(config, reason):
    """Fetch a new OAuth token and return new state."""
    LOG.info("Refreshing token (%s)...", reason)
    opener = build_opener(config["auth_verify_tls"], config["auth_use_proxy"])
    status, resp = http_request(
        opener,
        config["auth_url"],
        method="POST",
        headers={
            "Authorization": basic_auth_header(config["client_id"], config["client_secret"]),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
        timeout=config["auth_timeout"],
    )
    if status != 200:
        if status in (401, 403):
            LOG.error(
                "Token endpoint rejected credentials (HTTP %s) — check client_id/client_secret.",
                status,
            )
        raise RuntimeError(f"Token request returned HTTP {status}: {resp[:200]!r}")
    try:
        token = json.loads(resp).get("access_token")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid token response: {exc}") from exc
    if not token:
        raise RuntimeError("Token endpoint response missing access_token")

    LOG.info("Token refreshed successfully.")
    return {"token": token, "last_refresh": time.time()}


def ensure_fresh_token(config, state):
    """Refresh the token if missing or older than the configured interval."""
    if state["token"] is None:
        return refresh_token(config, "no token yet")
    age = time.time() - state["last_refresh"]
    if age >= config["token_refresh_interval"]:
        return refresh_token(
            config, f"token age {int(age)}s >= {config['token_refresh_interval']}s"
        )
    return state


# ── Export / import ─────────────────────────────────────────────────────────

def export_window(config, token, window_seconds):
    """Export the last `window_seconds` of data from the remote endpoint as gzip bytes."""
    now = int(time.time())
    start = now - window_seconds
    params = urllib.parse.urlencode(
        [("match[]", config["match"]), ("start", start), ("end", now)]
    ).encode()
    opener = build_opener(config["source_verify_tls"], config["source_use_proxy"])
    status, body = http_request(
        opener,
        config["export_url"],
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip",
        },
        data=params,
        timeout=config["source_timeout"],
    )
    if status in (401, 403):
        raise AuthError(f"export returned HTTP {status}")
    if status != 200:
        raise RuntimeError(f"export returned HTTP {status}: {body[:200]!r}")
    return body


def import_auth_header(config):
    """Authorization header value for the import endpoint, or None if not configured."""
    if config["import_bearer_token"]:
        return f"Bearer {config['import_bearer_token']}"
    if config["import_username"]:
        return basic_auth_header(config["import_username"], config["import_password"])
    return None


def import_dump(config, gzipped):
    """Import gzip-compressed export bytes into the local VictoriaMetrics."""
    headers = {"Content-Encoding": "gzip"}
    auth = import_auth_header(config)
    if auth:
        headers["Authorization"] = auth
    # Redirects are not followed: urllib would turn the POST into a bodiless GET and
    # forward the Authorization header to the new location.
    opener = build_opener(
        config["local_verify_tls"], config["local_use_proxy"], follow_redirects=False
    )
    status, body = http_request(
        opener,
        config["import_url"],
        method="POST",
        headers=headers,
        data=gzipped,
        timeout=config["local_timeout"],
    )
    if status in (401, 403):
        if auth:
            LOG.error(
                "Import endpoint rejected the credentials (HTTP %s) — check [local] "
                "username/password or bearer_token.",
                status,
            )
        else:
            LOG.error(
                "Import endpoint requires credentials (HTTP %s) — set [local] "
                "username/password or bearer_token.",
                status,
            )
        # No response body here: an auth proxy may echo the rejected credentials.
        raise RuntimeError(f"Import request returned HTTP {status}")
    if 300 <= status < 400:
        LOG.error(
            "Import endpoint redirected (HTTP %s); redirects are not followed — set "
            "import_url to the final URL.",
            status,
        )
        raise RuntimeError(f"Import request returned HTTP {status}")
    if status not in (200, 204):
        raise RuntimeError(f"Import request returned HTTP {status}: {body[:200]!r}")


def is_gzip(data):
    return len(data) >= 2 and data[0] == 0x1F and data[1] == 0x8B


def prune_old_dumps(dump_dir, keep_last):
    """Keep only the newest `keep_last` dump files in dump_dir; delete older ones."""
    dumps = sorted(
        glob.glob(os.path.join(dump_dir, "*.json.gz")), key=os.path.getmtime
    )
    for path in dumps[:-keep_last]:
        try:
            os.remove(path)
            LOG.info("Pruned old dump %s", os.path.basename(path))
        except OSError as exc:
            LOG.warning("Could not remove %s: %s", path, exc)


def dump_window(config, state, window_seconds, prefix):
    """Export + import one window. Refreshes the token on auth failure. Returns state."""
    try:
        data = export_window(config, state["token"], window_seconds)
    except AuthError as exc:
        LOG.warning("Authentication failed (%s); refreshing token and retrying.", exc)
        state = refresh_token(config, "auth failure")
        data = export_window(config, state["token"], window_seconds)

    if not is_gzip(data):
        data = gzip.compress(data)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dump_path = os.path.join(config["dump_dir"], f"{prefix}_{stamp}.json.gz")
    with open(dump_path, "wb") as fh:
        fh.write(data)
    LOG.info("Wrote %d bytes to %s", len(data), dump_path)

    import_dump(config, data)
    LOG.info("Imported %s into local VictoriaMetrics.", os.path.basename(dump_path))

    if config["delete_after_import"]:
        try:
            os.remove(dump_path)
        except OSError as exc:
            LOG.warning("Could not remove %s: %s", dump_path, exc)
    elif config["keep_last_dumps"] > 0:
        prune_old_dumps(config["dump_dir"], config["keep_last_dumps"])

    return state


# ── Runtime ─────────────────────────────────────────────────────────────────

def make_stop_flag():
    """Return a one-element mutable flag toggled by SIGINT/SIGTERM."""
    flag = {"stop": False}

    def handle(signum, _frame):
        LOG.info("Received signal %s; shutting down after current cycle.", signum)
        flag["stop"] = True

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)
    return flag


def interruptible_sleep(seconds, stop_flag):
    """Sleep in small slices so shutdown stays responsive."""
    deadline = time.monotonic() + seconds
    while not stop_flag["stop"] and time.monotonic() < deadline:
        time.sleep(min(0.5, deadline - time.monotonic()))


def setup_logging(log_file):
    handlers = [logging.StreamHandler(sys.stdout)]
    file_error = None
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            handlers.append(logging.FileHandler(log_file))
        except OSError as exc:
            file_error = exc  # fall back to stdout-only; log after handlers are set up
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        handlers=handlers,
    )
    if file_error:
        LOG.warning("Could not open log_file %s (%s); logging to stdout only.", log_file, file_error)


def run(config):
    setup_logging(config["log_file"])
    LOG.info("Loaded config from %s", config["path"])
    LOG.info(
        "Dump every %ds, window %ds, dumps -> %s",
        config["dump_interval"],
        config["window_seconds"],
        config["dump_dir"],
    )
    os.makedirs(config["dump_dir"], exist_ok=True)
    if config["backfill_enabled"]:
        LOG.info(
            "Backfill enabled: every %ds re-dump the last %ds.",
            config["backfill_interval"],
            config["backfill_window"],
        )

    stop_flag = make_stop_flag()
    state = new_token_state()
    last_backfill = 0.0  # 0 => run a backfill on the first cycle after startup

    while not stop_flag["stop"]:
        cycle_start = time.monotonic()
        try:
            state = ensure_fresh_token(config, state)
            state = dump_window(config, state, config["window_seconds"], "export")
            if config["backfill_enabled"] and (
                time.time() - last_backfill >= config["backfill_interval"]
            ):
                LOG.info("Running backfill dump (last %ds).", config["backfill_window"])
                state = dump_window(
                    config, state, config["backfill_window"], "backfill"
                )
                last_backfill = time.time()
        except Exception:
            LOG.exception("Dump cycle failed")

        elapsed = time.monotonic() - cycle_start
        interruptible_sleep(max(0.0, config["dump_interval"] - elapsed), stop_flag)

    LOG.info("Dumper stopped.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Periodic VictoriaMetrics Dumper.")
    ap.add_argument(
        "-c",
        "--config",
        default=os.environ.get("DUMPER_CONFIG", DEFAULT_CONFIG_PATH),
        help=f"Path to config file (default: {DEFAULT_CONFIG_PATH})",
    )
    args = ap.parse_args(argv)
    try:
        run(load_config(args.config))
    except Exception:
        # Startup failures (bad/missing config, unwritable dump_dir) land here.
        # LOG uses the file+stdout handlers if setup_logging already ran, else
        # the stderr fallback handler.
        LOG.exception("Fatal error during startup")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
