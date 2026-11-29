"""Shared state and helpers of the host: constants, the record store (`.coven/state/host.json`), the host lock and start-up self-check,
the notes and statuses a host posts, and the log line for an error a step swallows."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .. import agents, board, config, events, work


STATE_FILE = "host.json"


DEFAULT_SLOTS = 2


DEFAULT_REVIEW_LIMIT = 3


RUN_TIMEOUT = 1800


ATTEMPTS = 2          # a build agent gets one more try when its change was refused


PRESENCE_EVERY = 60


CHAIR_RENEW_EVERY = 40  # seconds; the cloud lease lasts 120


PROGRESS_EVERY = 20   # seconds between progress lines of a running witch


PROGRESS_CHARS = 160


# runner(cwd, agent, prompt, env, timeout) -> (final text | None, error | None)
Runner = Callable[[Path, str, str, dict, int], "tuple[str | None, str | None]"]


# ----------------------------------------------------------------- swallowed errors

_LOG = logging.getLogger("coven.host")


_SWALLOWED: dict[tuple, float] = {}  # (where, ref, error type) -> when it was last logged, so a loop does not repeat itself


SWALLOWED_REPEAT = 300.0             # seconds before the same swallowed error is logged again


def _swallowed(where: str, error: BaseException, ref: str | None = None) -> None:
    """A step that must not stop the host failed and the host went on: say so in the log, with the task and the error type.
    The same error is logged again only after SWALLOWED_REPEAT seconds, so a poll loop does not fill the log."""
    key = (where, ref, type(error).__name__)
    now = time.monotonic()
    if key in _SWALLOWED and now - _SWALLOWED[key] < SWALLOWED_REPEAT:
        return
    if len(_SWALLOWED) > 500:
        _SWALLOWED.clear()
    _SWALLOWED[key] = now
    _LOG.warning("host: %s skipped%s: %s: %s", where, f" for {ref}" if ref else "", type(error).__name__, str(error)[:200])


class HostError(Exception):
    """Refused: the message says what to do."""


# ------------------------------------------------------------------ the agent run


def pinned(name: str, agent: str) -> str | None:
    """COVEN_<name>_<SLUG> (slug upper-cased, '-' as '_'), else COVEN_<name>, else None."""
    slug = agent.upper().replace("-", "_")
    return os.environ.get(f"COVEN_{name}_{slug}") or os.environ.get(f"COVEN_{name}") or None


# ------------------------------------------------------------------------- state


_LOCK = threading.RLock()


def _path(root: Path) -> Path:
    return config.state_dir(root) / STATE_FILE


def load(root: Path) -> dict:
    with _LOCK:
        try:
            data = json.loads(_path(root).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


def _update(root: Path, ref: str, **fields) -> dict:
    with _LOCK:
        data = load(root)
        record = {**data.get(ref, {"task": ref}), **fields}
        data[ref] = record
        _save(root, data)
        return record


def _forget(root: Path, ref: str) -> None:
    with _LOCK:
        data = load(root)
        if data.pop(ref, None) is not None:
            _save(root, data)


def _save(root: Path, data: dict) -> None:
    target = _path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(target)


# ---------------------------------------------------------------------- worktrees


def _slug(task: dict) -> str:
    return work.branch_for(task).removeprefix("coven/")


def worktree_dir(root: Path, name: str) -> Path:
    return config.coven_dir(root) / "worktrees" / name


HOST_LOCK = "host.lock"


def hold_host_lock(root: Path):
    """One host per working copy. Two would share one name and one host id, so the cloud would take them for one
    claimant: both would win the same claim and answer the same message twice. Returns the open lock file (keep it
    for the life of the process), or None when another host already runs here."""
    try:
        import fcntl
    except ImportError:  # not POSIX: no lock, as before
        return open(os.devnull)
    path = config.state_dir(root) / HOST_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def host_lock_pid(root: Path) -> str:
    try:
        return (config.state_dir(root) / HOST_LOCK).read_text().strip() or "unknown"
    except OSError:
        return "unknown"


NODE_MIN = (22, 18)


KIRO_HOST = "app.kiro.dev"  # kiro-cli reaches Kiro through names like this one, which have no IPv6 address


SLOW_DNS_SECONDS = 3.0


def slow_dns(host: str = KIRO_HOST, limit: float = SLOW_DNS_SECONDS, resolve=None) -> float | None:
    """Seconds a full lookup (IPv4 and IPv6) of `host` takes, when it is longer than `limit`; else None.

    WSL's DNS tunnel can leave IPv6 lookups unanswered for names that have no IPv6 address: each one then waits
    out its timeout, and kiro-cli gives up loading its models. It reads like a Kiro outage; it is this machine."""
    import socket
    import threading
    resolve = resolve or (lambda: socket.getaddrinfo(host, 443))
    done = threading.Event()

    def look():
        try:
            resolve()
        except OSError:
            pass
        done.set()

    started = time.monotonic()
    threading.Thread(target=look, daemon=True).start()
    if done.wait(limit):
        return None
    done.wait(10)
    return round(time.monotonic() - started, 1)


def self_check(root: Path, run=subprocess.run, which=shutil.which, dns=slow_dns) -> tuple[list[str], list[str]]:
    """What a build needs on this machine, checked before the first task (not found out by a failed build).

    Fixes what it can (the main checkout's `npm ci`, which every worktree links) and returns (fixed, problems),
    each one plain sentence. Only what this repository uses is checked."""
    fixed, problems = [], []
    waited = dns()
    if waited:
        problems.append(f"looking up {KIRO_HOST} takes {waited} s on this machine (IPv6 lookups hang): kiro-cli cannot load its models and every run "
                        "fails as if Kiro were down. On WSL set dnsTunneling=false under [wsl2] in %UserProfile%\\.wslconfig, then `wsl --shutdown`.")
    if not which("git"):
        problems.append("git is not on PATH: the host cannot make worktrees or commits.")
    if (root / "Makefile").exists() and not which("make"):
        problems.append("make is not on PATH: `make verify` cannot run.")
    for package in (rel for rel in ("server", "server/worker") if (root / rel / "package.json").exists()):
        node = which("node")
        if not node:
            problems.append(f"node is not on PATH: {package}'s tests cannot run (Node {NODE_MIN[0]}.{NODE_MIN[1]} or newer).")
            break
        if not (root / package / "node_modules").is_dir():
            if not which("npm") or not (root / package / "package-lock.json").exists():
                problems.append(f"{package}/node_modules is missing: run `npm ci` in {package}.")
                continue
            done = run(["npm", "ci", "--no-audit", "--no-fund"], cwd=root / package, capture_output=True, text=True, check=False)
            if done.returncode == 0:
                fixed.append(f"installed {package}'s dependencies (npm ci); worktrees link them.")
            else:
                problems.append(f"`npm ci` failed in {package}: {(done.stderr or done.stdout or '').strip().splitlines()[-1:] or ['no output']}"[:300])
    node = which("node")
    if node and any((root / rel / "package.json").exists() for rel in ("server",)):
        out = run([node, "-p", "process.versions.node"], capture_output=True, text=True, check=False).stdout.strip()
        try:
            if tuple(int(x) for x in out.split(".")[:2]) < NODE_MIN:
                problems.append(f"node {out} is too old: Coven needs {NODE_MIN[0]}.{NODE_MIN[1]} or newer.")
        except ValueError:
            pass
    return fixed, problems


# The task key and attempt number of each run this host has started (ref -> (task_key, attempt)): every event of the run carries them.
_RUNS: dict[str, tuple[str, int]] = {}


def _run_stamp(ref: str) -> dict:
    key, attempt = _RUNS.get(ref) or (None, None)
    return {"key": key, "attempt": attempt}


def _note(root: Path, text: str, agent: str, ref: str, kind: str | None = None, host_says: bool = False) -> None:
    """A note under the witch's name. `host_says`: the host's own words (a failure, a question), not her work."""
    kind = kind or agents.info(agent)["note_kind"]
    try:
        board.post(root, text, kind=kind, task=ref, role=agents.info(agent)["role"], agent=agent, **_run_stamp(ref))
    except Exception as exc:  # noqa: BLE001 - the note is a courtesy; the work is the work
        _swallowed("_note", exc, ref)
        return
    if not host_says and not agents.produces_note(agent, kind):
        _role_warning(root, agent, ref, f"note:{kind}")


def _role_warning(root: Path, agent: str, ref: str, produced: str) -> None:
    """Report-only: the run is never blocked by its role (spec task-keys-and-roles, R4.1)."""
    try:
        board.role_warning(root, agent, ref, produced, agents.ROLES[agent]["produces"], key=_run_stamp(ref)["key"])
    except Exception as exc:  # noqa: BLE001
        _swallowed("_role_warning", exc, ref)


def _status(root: Path, ref: str, state: str, agent: str, detail: str | None = None, branch: str | None = None, verdict: str | None = None,
            failure: dict | None = None, step: str | None = None) -> None:
    """Tell the board where the task stands. A courtesy: the work never waits on it.

    `step` is a progress line of a running witch; board.task_status has no field for it yet, so it travels as the detail."""
    try:
        extra = {"failure": failure} if failure else {}
        board.task_status(root, ref, state, agent=agent, detail=step or detail, branch=branch, verdict=verdict, **extra, **_run_stamp(ref))
    except Exception as exc:  # noqa: BLE001
        _swallowed("_status", exc, ref)


def _lease_lost(root: Path, ref: str) -> dict | None:
    """Before a host commits or submits, it asks the cloud whether it still holds the claim (spec multi-host, R3.1).

    A lapsed lease ends the run without a commit; the worktree stays for whoever holds the task now."""
    claim = board.claim_of(root, ref)
    if not claim or board.holds(root, claim["claim_id"]):
        return None
    reason = "lease lost: another host may hold the task now; nothing was committed"
    _note(root, f"{ref}: {reason}", (load(root).get(ref) or {}).get("agent") or agents.DEFAULT, ref, kind="question", host_says=True)
    _update(root, ref, state="failed", error=reason, finished_at=events.now_iso())
    _status(root, ref, "failed", (load(root).get(ref) or {}).get("agent") or agents.DEFAULT, reason)
    return {"action": "failed", "task": ref, "agent": (load(root).get(ref) or {}).get("agent") or agents.DEFAULT, "error": reason}


def marked_done(root: Path, ref: str) -> bool:
    """True when a person marked `ref` done on the board (a fresh read; an unreachable board says False)."""
    try:
        view = board.read(root) or {}
    except Exception as exc:  # noqa: BLE001
        _swallowed("marked_done", exc, ref)
        return False
    return any(f"{s.get('spec')}#{t.get('task_id')}" == ref and t.get("doer_state") == "done"
               for s in view.get("specs") or [] for t in s.get("tasks") or [])


def _stop_done(root: Path, task: dict, agent: str, branch: str, path: Path | None = None) -> dict:
    """A person marked the task done while the host worked: no submit, the claim is released, the branch stays (never deleted)."""
    ref = f"{task['spec']}#{task['task_id']}"
    try:
        tip = work._git(path or root, "rev-parse", "--short", branch)
    except Exception as exc:  # noqa: BLE001
        _swallowed("_stop_done", exc, ref)
        tip = "no commit yet"
    work._release_quietly(root, ref, "marked done")
    _note(root, f"{ref} was marked done, so nothing was submitted. Local branch {branch} is kept at {tip} (not pushed, not deleted)."[:400],
          agent, ref, kind="question", host_says=True)
    _update(root, ref, state="submitted", branch=branch, error=None)
    return {"action": "skipped", "task": ref, "agent": agent, "branch": branch, "commit": tip, "reason": "marked done"}


CHAIR = "grey-witch"


COUNCIL_SPEC = "council"


MAX_JOBS = 6


PLANNER = "elder-witch"


MAX_PLAN_TASKS = 5


REVIEWERS = (("white-hat", "t", "Test"), ("black-hat", "x", "Attack"), ("elder-witch", "d", "Design review"))


VERDICT = re.compile(r"^\s*VERDICT:\s*(pass|changes)\b[\s:—–-]*(.*)$", re.I | re.M)


MAX_REVIEW_ROUNDS = 3   # the first review and two reworks; then a person decides


def short_text(text: object, n: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


SA = "elder-witch"
