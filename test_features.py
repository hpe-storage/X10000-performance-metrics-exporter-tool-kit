#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright Hewlett Packard Enterprise Development LP
# SPDX-License-Identifier: MIT
"""Feature tests for the X10k Performance Telemetry Dumper.

Mocks the HTTP layer so no real remote/local endpoints are needed.
Run:  python3 test_features.py
"""

import gzip
import json
import os
import sys
import tempfile
import time
import traceback

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import asynchronous_dump as d
import manual_export as bf

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -> {detail}" if detail and not cond else ""))


# ── Fake HTTP layer ──────────────────────────────────────────────────────────
class FakeHTTP:
    """Replaces d.http_request. Routes by URL substring; records calls."""

    def __init__(self):
        self.calls = []
        self.token_status = 200
        self.token_body = json.dumps({"access_token": "TOK123"}).encode()
        self.export_status = 200
        self.export_body = gzip.compress(b'{"metric":{"__name__":"x"},"values":[1]}')
        self.export_queue = []  # optional per-call (status,body) overrides for export
        self.import_status = 204
        self.import_body = b""

    def __call__(self, opener, url, method="GET", headers=None, data=None, timeout=60):
        self.calls.append({"url": url, "method": method, "headers": headers or {}})
        if "oauth" in url or "token" in url:
            return self.token_status, self.token_body
        if "export" in url:
            if self.export_queue:
                return self.export_queue.pop(0)
            return self.export_status, self.export_body
        if "import" in url:
            return self.import_status, self.import_body
        return 404, b"unrouted"


def base_config(tmp):
    return {
        "path": "mem",
        "dump_dir": tmp,
        "dump_interval": 15,
        "window_seconds": 30,
        "log_file": "",
        "delete_after_import": False,
        "keep_last_dumps": 0,
        "backfill_enabled": False,
        "backfill_interval": 3600,
        "backfill_window": 3600,
        "export_url": "https://remote/api/v1/export",
        "match": '{__name__!=""}',
        "source_verify_tls": False,
        "source_use_proxy": False,
        "source_timeout": 60,
        "import_url": "http://localhost:8428/api/v1/import",
        "local_verify_tls": False,
        "local_use_proxy": False,
        "local_timeout": 60,
        "import_username": "",
        "import_password": "",
        "import_bearer_token": "",
        "auth_url": "https://remote/oauth/token",
        "client_id": "id",
        "client_secret": "sec",
        "token_refresh_interval": 3600,
        "auth_verify_tls": False,
        "auth_use_proxy": False,
        "auth_timeout": 30,
    }


# ── 1. Config loading ────────────────────────────────────────────────────────
def test_config_loading():
    # Use a scratch ini with known values; the repo's config.ini is a live,
    # user-editable file and shouldn't be asserted against for specific values.
    with tempfile.TemporaryDirectory() as tmp:
        ini_path = os.path.join(tmp, "test.ini")
        with open(ini_path, "w") as fh:
            fh.write(
                "[general]\n"
                f"dump_dir = {tmp}\n"
                "dump_interval_seconds = 15\n"
                "window_seconds = 30\n"
                "delete_after_import = false\n"
                "[source]\n"
                "export_url = https://example/api/v1/export\n"
                "[local]\n"
                "import_url = http://localhost:8428/api/v1/import\n"
                "[auth]\n"
                "auth_url = https://example/oauth/token\n"
                "client_id = id\n"
                "client_secret = sec\n"
            )
        cfg = d.load_config(ini_path)
        check("config: dump_interval typed int", cfg["dump_interval"] == 15)
        check("config: window_seconds typed int", cfg["window_seconds"] == 30)
        check("config: bool delete_after_import", cfg["delete_after_import"] is False)
        check("config: match selector default present", cfg["match"] == '{__name__!=""}')
        check("config: required export_url", cfg["export_url"].startswith("https://"))

        # env var overrides secret
        os.environ["DUMPER_CLIENT_SECRET"] = "fromenv"
        cfg2 = d.load_config(ini_path)
        check("config: env overrides client_secret", cfg2["client_secret"] == "fromenv")
        del os.environ["DUMPER_CLIENT_SECRET"]

    # sanity check the real repo config.ini still parses and has required fields
    cfg = d.load_config(os.path.join(REPO, "config.ini"))
    check("config.ini: parses successfully", isinstance(cfg["dump_interval"], int))
    check("config.ini: has export_url", bool(cfg["export_url"]))

    # missing required option raises
    with tempfile.TemporaryDirectory() as t:
        p = os.path.join(t, "bad.ini")
        with open(p, "w") as fh:
            fh.write("[general]\n")  # no dump_dir -> required error
        try:
            d.load_config(p)
            check("config: missing required raises", False)
        except KeyError:
            check("config: missing required raises", True)

    # unreadable file raises FileNotFoundError
    try:
        d.load_config("/tmp/does-not-exist-xyz.ini")
        check("config: missing file raises", False)
    except FileNotFoundError:
        check("config: missing file raises", True)


# ── 2. Small helpers ─────────────────────────────────────────────────────────
def test_helpers():
    check("is_gzip: true for gzip", d.is_gzip(gzip.compress(b"hi")))
    check("is_gzip: false for plain", not d.is_gzip(b"{}"))
    check("is_gzip: false for short", not d.is_gzip(b"\x1f"))
    hdr = d.basic_auth_header("user", "pass")
    import base64
    check("basic_auth_header", base64.b64decode(hdr.split()[1]) == b"user:pass")


# ── 3. manual_export.parse_duration ──────────────────────────────────────────
def test_parse_duration():
    check("duration: 30s", bf.parse_duration("30s") == 30)
    check("duration: 90m", bf.parse_duration("90m") == 5400)
    check("duration: 24h", bf.parse_duration("24h") == 86400)
    check("duration: 2d", bf.parse_duration("2d") == 172800)
    check("duration: bare int seconds", bf.parse_duration("3600") == 3600)
    for bad in ("0", "-5", "10x", "abc", ""):
        try:
            bf.parse_duration(bad)
            check(f"duration: reject '{bad}'", False)
        except Exception:
            check(f"duration: reject '{bad}'", True)


def test_manual_export_default_duration():
    import logging

    d.http_request = FakeHTTP()
    seen = []
    orig_dump_window = d.dump_window
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    try:
        d.dump_window = lambda cfg, st, window, prefix: seen.append((window, prefix)) or st
        with tempfile.TemporaryDirectory() as tmp:
            ini_path = os.path.join(tmp, "test.ini")
            with open(ini_path, "w") as fh:
                fh.write(
                    "[general]\n"
                    f"dump_dir = {tmp}\n"
                    "[source]\n"
                    "export_url = https://example/api/v1/export\n"
                    "[local]\n"
                    "import_url = http://localhost:8428/api/v1/import\n"
                    "[auth]\n"
                    "auth_url = https://example/oauth/token\n"
                    "client_id = id\n"
                    "client_secret = sec\n"
                )
            bf.main(["-c", ini_path])
            bf.main(["-c", ini_path, "-d", "90m"])
    finally:
        d.dump_window = orig_dump_window
        root.handlers = saved_handlers
        root.level = saved_level
    check("manual_export: --duration defaults to 24h", seen[:1] == [(86400, "manual-export")], seen)
    check("manual_export: explicit --duration is honoured", seen[1:] == [(5400, "manual-export")], seen)


# ── 4. Token management ──────────────────────────────────────────────────────
def test_token():
    fake = FakeHTTP()
    d.http_request = fake
    with tempfile.TemporaryDirectory() as tmp:
        cfg = base_config(tmp)
        st = d.new_token_state()
        check("token: initial empty", st["token"] is None and st["last_refresh"] == 0)

        st = d.ensure_fresh_token(cfg, st)
        check("token: fetched when missing", st["token"] == "TOK123")
        check("token: refresh uses POST", fake.calls[-1]["method"] == "POST")

        # fresh token not refreshed
        before = st["last_refresh"]
        st = d.ensure_fresh_token(cfg, st)
        check("token: not refreshed while fresh", st["last_refresh"] == before)

        # age-based refresh
        st["last_refresh"] = time.time() - 4000
        st = d.ensure_fresh_token(cfg, st)
        check("token: refreshed when aged", st["last_refresh"] > before)

        # error: non-200
        fake.token_status = 500
        try:
            d.refresh_token(cfg, "test")
            check("token: non-200 raises", False)
        except RuntimeError:
            check("token: non-200 raises", True)
        fake.token_status = 200

        # 401/403 from token endpoint logs a credential-rejection error
        import logging as _logging

        for code in (401, 403):
            fake.token_status = code
            records = []
            handler = _logging.Handler()
            handler.emit = lambda r: records.append(r.getMessage())
            d.LOG.addHandler(handler)
            try:
                d.refresh_token(cfg, "test")
                raised = False
            except RuntimeError:
                raised = True
            finally:
                d.LOG.removeHandler(handler)
            check(
                f"token: {code} logs credential rejection + raises",
                raised and any("rejected credentials" in m for m in records),
            )
        fake.token_status = 200

        # error: missing access_token
        fake.token_body = json.dumps({"nope": 1}).encode()
        try:
            d.refresh_token(cfg, "test")
            check("token: missing access_token raises", False)
        except RuntimeError:
            check("token: missing access_token raises", True)

        # error: invalid JSON
        fake.token_body = b"not-json"
        try:
            d.refresh_token(cfg, "test")
            check("token: invalid JSON raises", False)
        except RuntimeError:
            check("token: invalid JSON raises", True)


# ── 5. export / import status handling ───────────────────────────────────────
def test_export_import():
    fake = FakeHTTP()
    d.http_request = fake
    with tempfile.TemporaryDirectory() as tmp:
        cfg = base_config(tmp)
        body = d.export_window(cfg, "TOK", 30)
        check("export: returns body on 200", d.is_gzip(body))
        # verify bearer + gzip accept headers
        eh = [c for c in fake.calls if "export" in c["url"]][-1]["headers"]
        check("export: sends Bearer token", eh.get("Authorization") == "Bearer TOK")
        check("export: requests gzip", eh.get("Accept-Encoding") == "gzip")

        for code in (401, 403):
            fake.export_status = code
            try:
                d.export_window(cfg, "TOK", 30)
                check(f"export: {code} -> AuthError", False)
            except d.AuthError:
                check(f"export: {code} -> AuthError", True)
        fake.export_status = 500
        try:
            d.export_window(cfg, "TOK", 30)
            check("export: 500 -> RuntimeError", False)
        except RuntimeError:
            check("export: 500 -> RuntimeError", True)
        fake.export_status = 200

        # import accepts 200 and 204
        for code in (200, 204):
            fake.import_status = code
            try:
                d.import_dump(cfg, b"gz")
                check(f"import: {code} accepted", True)
            except Exception as e:
                check(f"import: {code} accepted", False, str(e))
        fake.import_status = 500
        try:
            d.import_dump(cfg, b"gz")
            check("import: 500 -> RuntimeError", False)
        except RuntimeError:
            check("import: 500 -> RuntimeError", True)
        fake.import_status = 204


# ── 6. dump_window: file write, naming, gzip, retention, retry ───────────────
def test_dump_window():
    fake = FakeHTTP()
    d.http_request = fake
    with tempfile.TemporaryDirectory() as tmp:
        cfg = base_config(tmp)
        st = {"token": "TOK", "last_refresh": time.time()}

        st = d.dump_window(cfg, st, 30, "export")
        files = os.listdir(tmp)
        check("dump: one file written", len(files) == 1)
        check("dump: prefix + .json.gz naming",
              files[0].startswith("export_") and files[0].endswith(".json.gz"))
        with open(os.path.join(tmp, files[0]), "rb") as fh:
            check("dump: file content is gzip", d.is_gzip(fh.read()))

        # plain (non-gzip) export gets compressed before write
        fake.export_body = b'{"plain":true}'
        st = d.dump_window(cfg, st, 30, "export")
        newest = sorted(os.listdir(tmp))[-1]
        with open(os.path.join(tmp, newest), "rb") as fh:
            raw = fh.read()
        check("dump: plain body compressed to gzip", d.is_gzip(raw))
        check("dump: gzip roundtrips to original",
              gzip.decompress(raw) == b'{"plain":true}')
        fake.export_body = gzip.compress(b'{"metric":1}')

    # delete_after_import removes the file
    with tempfile.TemporaryDirectory() as tmp:
        cfg = base_config(tmp)
        cfg["delete_after_import"] = True
        st = {"token": "TOK", "last_refresh": time.time()}
        d.dump_window(cfg, st, 30, "export")
        check("dump: delete_after_import leaves no files", os.listdir(tmp) == [])

    # auth-failure retry path: first export 401, refresh, then succeed
    with tempfile.TemporaryDirectory() as tmp:
        cfg = base_config(tmp)
        fake.export_queue = [(401, b""), (200, gzip.compress(b'{"ok":1}'))]
        st = {"token": "OLD", "last_refresh": time.time()}
        st = d.dump_window(cfg, st, 30, "export")
        check("dump: token refreshed after 401", st["token"] == "TOK123")
        check("dump: file written after retry", len(os.listdir(tmp)) == 1)
        fake.export_queue = []


# ── 7. prune_old_dumps / keep_last_dumps ─────────────────────────────────────
def test_pruning():
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for i in range(5):
            p = os.path.join(tmp, f"export_{i}.json.gz")
            with open(p, "wb") as fh:
                fh.write(b"x")
            os.utime(p, (i, i))  # ascending mtime
            paths.append(p)
        d.prune_old_dumps(tmp, 2)
        remaining = sorted(os.listdir(tmp))
        check("prune: keeps newest N", remaining == ["export_3.json.gz", "export_4.json.gz"])

    # keep_last_dumps enforced through dump_window
    fake = FakeHTTP()
    d.http_request = fake

    # dump filenames use second-resolution timestamps; fake the clock so each
    # dump gets a unique name (mirrors the real 15s spacing between cycles).
    class _Now:
        def __init__(self, s):
            self.s = s

        def strftime(self, _fmt):
            return f"20250101T0000{self.s:02d}Z"

    class _FakeDT:
        counter = 0

        @classmethod
        def now(cls, _tz=None):
            cls.counter += 1
            return _Now(cls.counter)

    orig_dt = d.datetime
    d.datetime = _FakeDT
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = base_config(tmp)
            cfg["keep_last_dumps"] = 3
            st = {"token": "TOK", "last_refresh": time.time()}
            for _ in range(6):
                st = d.dump_window(cfg, st, 30, "export")
            check("dump: keep_last_dumps caps file count", len(os.listdir(tmp)) == 3)
    finally:
        d.datetime = orig_dt


# ── 8. interruptible_sleep responsiveness ────────────────────────────────────
def test_interruptible_sleep():
    flag = {"stop": True}
    t0 = time.monotonic()
    d.interruptible_sleep(10, flag)
    check("sleep: returns immediately when stop set", time.monotonic() - t0 < 0.5)

    flag = {"stop": False}
    t0 = time.monotonic()
    d.interruptible_sleep(0.6, flag)
    dt = time.monotonic() - t0
    check("sleep: sleeps requested time when not stopped", 0.5 <= dt < 1.5, f"{dt:.2f}s")


# ── 9. setup_logging: unwritable log_file falls back to stdout ──────────────
def test_setup_logging_fallback():
    import logging

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # a file (not a directory) as the parent path makes makedirs fail
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w") as fh:
                fh.write("x")
            bad_log_file = os.path.join(blocker, "sub", "dumper.log")

            try:
                d.setup_logging(bad_log_file)
                ok = True
            except OSError:
                ok = False
            check("setup_logging: unwritable log_file does not raise", ok)
            check(
                "setup_logging: falls back to stream handler only",
                ok and len(logging.getLogger().handlers) == 1
                and isinstance(logging.getLogger().handlers[0], logging.StreamHandler),
            )
    finally:
        root.handlers = saved_handlers
        root.level = saved_level


# ── 10. main() returns non-zero on startup failure instead of raising ───────
def test_main_startup_failure():
    import logging

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    try:
        # a missing config file must not raise out of main(); it returns 1
        rc = d.main(["-c", "/tmp/definitely-missing-config-xyz.ini"])
        check("main: returns 1 on missing config", rc == 1)
    except Exception:
        check("main: returns 1 on missing config", False)
    finally:
        root.handlers = saved_handlers
        root.level = saved_level


# ── 11. import endpoint credentials (e.g. vmauth) ────────────────────────────
IMPORT_ENV = ("DUMPER_IMPORT_USERNAME", "DUMPER_IMPORT_PASSWORD", "DUMPER_IMPORT_BEARER_TOKEN")
HTTP_IMPORT = "http://localhost:8428/api/v1/import"
HTTPS_IMPORT = "https://vmauth.example:8427/api/v1/import"
SECRET = "S3cretValue"


def _write_ini(tmp, import_url, local_extra=""):
    path = os.path.join(tmp, "auth.ini")
    with open(path, "w") as fh:
        fh.write(
            "[general]\n"
            f"dump_dir = {tmp}\n"
            "[source]\n"
            "export_url = https://example/api/v1/export\n"
            "[local]\n"
            f"import_url = {import_url}\n"
            f"{local_extra}"
            "[auth]\n"
            "auth_url = https://example/oauth/token\n"
            "client_id = id\n"
            "client_secret = sec\n"
        )
    return path


def _load_error(path):
    """The ValueError message load_config raises, or None if the config loads."""
    try:
        d.load_config(path)
    except ValueError as exc:
        return str(exc)
    return None


def _clear_import_env():
    return {k: os.environ.pop(k, None) for k in IMPORT_ENV}


def _restore_env(saved):
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def test_import_auth_config():
    saved = _clear_import_env()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = d.load_config(_write_ini(tmp, HTTP_IMPORT))
            check("import auth: none configured -> empty values",
                  (cfg["import_username"], cfg["import_password"],
                   cfg["import_bearer_token"]) == ("", "", ""))
            check("import auth: none configured -> http:// still allowed",
                  cfg["import_url"] == HTTP_IMPORT)

            pw = "p%ss(w)rd%"
            cfg = d.load_config(
                _write_ini(tmp, HTTPS_IMPORT, f"username = vmuser\npassword = {pw}\n"))
            check("import auth: basic credentials loaded", cfg["import_username"] == "vmuser")
            check("import auth: password read literally (% kept)", cfg["import_password"] == pw)

            cfg = d.load_config(_write_ini(tmp, HTTPS_IMPORT, "username = vmuser\n"))
            check("import auth: username without password allowed",
                  cfg["import_username"] == "vmuser" and cfg["import_password"] == "")

            os.environ["DUMPER_IMPORT_PASSWORD"] = "fromenv"
            cfg = d.load_config(
                _write_ini(tmp, HTTPS_IMPORT, "username = vmuser\npassword = filepw\n"))
            check("import auth: env overrides password", cfg["import_password"] == "fromenv")
            del os.environ["DUMPER_IMPORT_PASSWORD"]

            err = _load_error(
                _write_ini(tmp, HTTP_IMPORT, f"username = vmuser\npassword = {SECRET}\n"))
            check("import auth: credentials + http:// rejected",
                  err is not None and "https://" in err, err)
            check("import auth: rejection does not echo the password",
                  err is not None and SECRET not in err)

            os.environ["DUMPER_IMPORT_BEARER_TOKEN"] = SECRET
            err = _load_error(_write_ini(tmp, HTTP_IMPORT))
            check("import auth: env token + http:// rejected",
                  err is not None and "https://" in err and SECRET not in err, err)
            del os.environ["DUMPER_IMPORT_BEARER_TOKEN"]

            err = _load_error(_write_ini(
                tmp, HTTPS_IMPORT, "username = u\npassword = p\nbearer_token = t\n"))
            check("import auth: bearer + basic together rejected",
                  err is not None and "not both" in err, err)

            err = _load_error(_write_ini(tmp, HTTPS_IMPORT, "password = p\n"))
            check("import auth: password without username rejected",
                  err is not None and "username" in err, err)

            for url in (f"https://vmuser:{SECRET}@vmauth.example/api/v1/import",
                        f"http://vmuser:{SECRET}@localhost/api/v1/import"):
                err = _load_error(_write_ini(tmp, url))
                check(f"import auth: credentials in {url.split(':')[0]} URL rejected, not echoed",
                      err is not None and "must not contain credentials" in err
                      and SECRET not in err, err)
    finally:
        _restore_env(saved)


def test_import_auth_requests():
    import logging

    fake = FakeHTTP()
    d.http_request = fake
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    d.LOG.addHandler(handler)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = base_config(tmp)

            def import_headers():
                d.import_dump(cfg, b"gz")
                return [c for c in fake.calls if "import" in c["url"]][-1]["headers"]

            h = import_headers()
            check("import auth: no Authorization header by default", "Authorization" not in h)
            check("import auth: gzip encoding still sent", h.get("Content-Encoding") == "gzip")

            cfg.update(import_url=HTTPS_IMPORT, import_username="vmuser", import_password="pw")
            check("import auth: basic header sent",
                  import_headers().get("Authorization") == d.basic_auth_header("vmuser", "pw"))

            cfg.update(import_password="")
            check("import auth: username-only basic header sent",
                  import_headers().get("Authorization") == d.basic_auth_header("vmuser", ""))

            cfg.update(import_username="", import_bearer_token="tok123")
            check("import auth: bearer header sent",
                  import_headers().get("Authorization") == "Bearer tok123")

            fake.import_status = 401
            fake.import_body = b"cannot authorize request with token tok123"
            records.clear()
            try:
                d.import_dump(cfg, b"gz")
                check("import auth: 401 -> RuntimeError", False)
            except RuntimeError as exc:
                check("import auth: 401 -> RuntimeError", True)
                check("import auth: 401 error omits the response body",
                      "tok123" not in str(exc), str(exc))
            check("import auth: 401 logs a credentials hint",
                  any("rejected the credentials" in r.getMessage() for r in records))

            cfg.update(import_bearer_token="")
            records.clear()
            try:
                d.import_dump(cfg, b"gz")
            except RuntimeError:
                pass
            check("import auth: 401 without credentials logs 'requires credentials'",
                  any("requires credentials" in r.getMessage() for r in records))
            fake.import_body = b""

            for code in (301, 302, 307, 308):
                fake.import_status = code
                try:
                    d.import_dump(cfg, b"gz")
                    check(f"import: {code} -> RuntimeError", False)
                except RuntimeError:
                    check(f"import: {code} -> RuntimeError", True)
            fake.import_status = 204
    finally:
        d.LOG.removeHandler(handler)


def test_import_redirect_not_followed():
    """Real local sockets: import_dump fails on a 302 instead of following it."""
    import http.server
    import threading

    received = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.command, self.headers.get("Authorization")))
            self.send_response(204)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)
    target_url = f"http://127.0.0.1:{target.server_address[1]}/elsewhere"

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

        def log_message(self, *_args):
            pass

    redirector = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    servers = (target, redirector)
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = base_config(tmp)
            cfg.update(
                import_url=f"http://127.0.0.1:{redirector.server_address[1]}/api/v1/import",
                import_bearer_token="tok123",
                local_timeout=5,
            )
            try:
                d.import_dump(cfg, b"payload")
                check("redirect: import_dump fails on 302", False)
            except RuntimeError as exc:
                check("redirect: import_dump fails on 302", "302" in str(exc), str(exc))
        check("redirect: redirect target received nothing", received == [], str(received))
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


def test_import_auth_startup_no_leak():
    import logging

    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    saved_env = _clear_import_env()
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    d.LOG.addHandler(handler)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["DUMPER_IMPORT_PASSWORD"] = SECRET
            rc = d.main(["-c", _write_ini(tmp, HTTP_IMPORT, "username = vmuser\n")])
            text = "\n".join(logging.Formatter().format(r) for r in records)
            check("startup: credentials + http:// -> main returns 1", rc == 1)
            check("startup: error explains the https:// requirement", "https://" in text)
            check("startup: logged error does not contain the password", SECRET not in text)
    finally:
        d.LOG.removeHandler(handler)
        _restore_env(saved_env)
        root.handlers = saved_handlers
        root.level = saved_level


def main():
    orig = d.http_request
    tests = [
        test_config_loading, test_helpers, test_parse_duration,
        test_manual_export_default_duration, test_token,
        test_export_import, test_dump_window, test_pruning, test_interruptible_sleep,
        test_setup_logging_fallback, test_main_startup_failure,
        test_import_auth_config, test_import_auth_requests,
        test_import_redirect_not_followed, test_import_auth_startup_no_leak,
    ]
    for t in tests:
        print(f"\n=== {t.__name__} ===")
        try:
            t()
        except Exception:
            FAIL.append(t.__name__)
            traceback.print_exc()
        finally:
            d.http_request = orig
    print(f"\n{'='*50}\nRESULT: {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("Failed:", ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
