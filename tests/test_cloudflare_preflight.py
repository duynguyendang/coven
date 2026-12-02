"""scripts/check-cloudflare.sh: advisory credentials hint (env only)."""
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-cloudflare.sh"


def run(**env):
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    base.update(env)
    return subprocess.run(["bash", str(SCRIPT)], env=base, capture_output=True, text=True)


def test_missing_both_names_them_and_exits_zero():
    r = run()
    assert r.returncode == 0
    assert "CLOUDFLARE_API_TOKEN" in r.stdout
    assert "CLOUDFLARE_ACCOUNT_ID" in r.stdout
    assert "wrangler login" in r.stdout


def test_missing_one_names_only_that_one():
    r = run(CLOUDFLARE_API_TOKEN="x")
    assert r.returncode == 0
    assert "missing from the environment: CLOUDFLARE_ACCOUNT_ID" in r.stdout


def test_all_set_is_quiet_success():
    r = run(CLOUDFLARE_API_TOKEN="x", CLOUDFLARE_ACCOUNT_ID="y")
    assert r.returncode == 0
    assert "missing" not in r.stdout


def test_strict_exits_one_only_when_missing():
    assert run(COVEN_CF_STRICT="1").returncode == 1
    assert run(COVEN_CF_STRICT="1", CLOUDFLARE_API_TOKEN="x", CLOUDFLARE_ACCOUNT_ID="y").returncode == 0


# --- scripts/check-cloudflare-url.sh against a local stub server ---
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

URL_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-cloudflare-url.sh"
LOGIN = b'<html><h2 id="login-title">Sign in</h2><input id="token-input"></html>'
PLACEHOLDER = b"<html>Hello world. Your Worker is live.</html>"


@pytest.fixture
def stub():
    servers = []

    def start(health, page):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/healthz":
                    self.send_response(health)
                    self.end_headers()
                    self.wfile.write(b"ok")
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(page)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_port}"

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def run_url(url=None):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if url is not None:
        env["COVEN_CF_URL"] = url
    return subprocess.run(["bash", str(URL_SCRIPT)], env=env, capture_output=True, text=True)


def test_url_ok_when_health_200_and_login_card(stub):
    assert run_url(stub(200, LOGIN)).returncode == 0


def test_url_fails_on_placeholder_page(stub):
    r = run_url(stub(200, PLACEHOLDER))
    assert r.returncode == 1 and "login card" in r.stderr


def test_url_fails_when_healthz_not_200(stub):
    r = run_url(stub(503, LOGIN))
    assert r.returncode == 1 and "503" in r.stderr


def test_url_unset_is_an_error():
    assert run_url().returncode == 2


def test_makefile_runs_hint_before_wrangler():
    mk = (Path(__file__).resolve().parent.parent / "Makefile").read_text()
    block = mk.split("deploy-cloudflare:\n", 1)[1]
    assert block.index("check-cloudflare.sh") < block.index("wrangler deploy")
