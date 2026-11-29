"""run-host.sh runs its interpreter from COVEN_PY (a fake python and a fake kiro-cli record argv)."""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(tmp_path, coven_py, args=(), base=("--agents", "elf"), cloud=True, **extra_env):
    """`cloud=False` runs with no cloud configured at all; otherwise a placeholder cloud and token are set unless given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.log"
    (bin_dir / "kiro-cli").write_text("#!/bin/sh\nexit 0\n")
    fake = bin_dir / "fakepy"
    fake.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$FAKE_LOG"\n'
        'case "$*" in *" doctor"*) echo "health: 200";; *" member"*) echo "a@b:c";; *"host agents"*) printf "green-witch build installed\nelf think installed\n";; *"host run"*) echo "COVEN_AUTONOMOUS=$COVEN_AUTONOMOUS" >> "$FAKE_LOG.env";; esac\n'
        'exit 0\n'
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("COVEN_AUTONOMOUS", "COVEN_CLOUD_URL", "COVEN_TOKEN")}
    if cloud:
        env.update(COVEN_CLOUD_URL="https://coven.example.invalid", COVEN_TOKEN="t0k")
    env.update(extra_env)
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        FAKE_LOG=str(log),
        COVEN_ROOT=str(tmp_path),
        COVEN_PY=coven_py.format(fake=fake),
    )
    r = subprocess.run(
        ["bash", str(ROOT / "run-host.sh"), *base, "--once", *args],
        env=env, capture_output=True, text=True, timeout=60,
    )
    lines = log.read_text().splitlines() if log.exists() else []
    seen = Path(f"{log}.env")
    r.env_seen = seen.read_text().splitlines() if seen.exists() else []  # the environment `coven host run` got
    return r, lines


def test_fake_python_is_used(tmp_path):
    r, lines = _run(tmp_path, "{fake}")
    assert r.returncode == 0, r.stderr
    assert lines and all("-m coven.cli" in ln for ln in lines)
    assert any("host run" in ln for ln in lines)


def test_py_with_spaces_and_quote_does_not_break(tmp_path):
    r, lines = _run(tmp_path, "{fake} -X it's")
    assert r.returncode == 0, r.stderr
    assert any(ln.startswith("-X it's -m coven.cli host run") for ln in lines)


def test_missing_interpreter_is_reported(tmp_path):
    r, _ = _run(tmp_path, "no-such-python-xyz")
    assert r.returncode == 1
    assert "no-such-python-xyz" in r.stderr


def test_stops_with_setup_instructions_when_no_cloud_is_configured(tmp_path):
    r, lines = _run(tmp_path, "{fake}", cloud=False)
    assert r.returncode == 1
    assert "COVEN_CLOUD_URL" in r.stderr and "coven login" in r.stderr
    assert not any("host run" in ln for ln in lines)


def test_stops_when_the_url_changes_but_no_token_is_given(tmp_path):
    r, lines = _run(tmp_path, "{fake}", cloud=False, COVEN_CLOUD_URL="https://coven.example.invalid")
    assert r.returncode == 1
    assert "COVEN_TOKEN" in r.stderr
    assert not any(" login " in f" {ln} " for ln in lines)


def test_logs_in_when_the_saved_login_points_elsewhere(tmp_path):
    r, lines = _run(tmp_path, "{fake}", COVEN_CLOUD_URL="https://coven.example.invalid", COVEN_TOKEN="t0k")
    assert r.returncode == 0, r.stderr
    logins = [ln for ln in lines if " login " in f" {ln} "]
    assert logins == ["-m coven.cli login --cloud-url https://coven.example.invalid --token t0k"]
    assert any(ln.endswith("relay down") for ln in lines), "the relay restarts on the new cloud"
    assert lines.index(logins[0]) < next(i for i, ln in enumerate(lines) if "host run" in ln)


def test_cloud_url_and_token_come_from_the_environment(tmp_path):
    r, lines = _run(tmp_path, "{fake}", COVEN_CLOUD_URL="https://cloud.example", COVEN_TOKEN="t0k")
    assert r.returncode == 0, r.stderr
    assert "-m coven.cli login --cloud-url https://cloud.example --token t0k" in lines


def test_the_local_runner_starts_autonomous_unless_told_otherwise(tmp_path):
    """run-host.sh sets COVEN_AUTONOMOUS=1 by default; `coven host run` itself stays opt-in (tests/test_cli.py)."""
    r, lines = _run(tmp_path, "{fake}")
    assert r.returncode == 0, r.stderr
    assert r.env_seen == ["COVEN_AUTONOMOUS=1"] and "autonomous mode on" in r.stdout
    assert "the Dev is not on this host" in r.stdout, "it says when nothing can be built"
    for args, env in (((), {"COVEN_AUTONOMOUS": "0"}), (("--manual",), {})):
        sub = tmp_path / f"run-{len(args)}"
        sub.mkdir()
        r, lines = _run(sub, "{fake}", args, **env)
        assert r.returncode == 0, r.stderr
        assert r.env_seen == ["COVEN_AUTONOMOUS=0"] and "autonomous mode on" not in r.stdout
        assert not any("--manual" in ln for ln in lines), "--manual is the script's own word, not passed on"


def test_every_witch_runs_by_default_and_no_dev_leaves_the_dev_out(tmp_path):
    """A plain ./run-host.sh runs all installed witches, the Dev included; --no-dev runs the rest."""
    r, lines = _run(tmp_path, "{fake}", base=())
    assert r.returncode == 0, r.stderr
    run = next(ln for ln in lines if "host run" in ln)
    assert "--agents" not in run and "the Dev is not on this host" not in r.stdout
    sub = tmp_path / "no-dev"
    sub.mkdir()
    r, lines = _run(sub, "{fake}", ("--no-dev",), base=())
    assert r.returncode == 0, r.stderr
    run = next(ln for ln in lines if "host run" in ln)
    assert run.endswith("--agents elf") and "the Dev is not on this host" in r.stdout
    sub = tmp_path / "all"
    sub.mkdir()
    r, lines = _run(sub, "{fake}", ("--all",), base=())
    assert r.returncode == 0, r.stderr
    assert "--agents" not in next(ln for ln in lines if "host run" in ln), "--all is still accepted and is the default"
