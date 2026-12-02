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
