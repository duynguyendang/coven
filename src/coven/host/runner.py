"""Running a witch: the `kiro-cli` command, its sessions and retries, a Kiro Web (cloud) run, and one witch asking another."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from .. import agents, board, config, consult, council, redact, work
from .common import HostError, PROGRESS_CHARS, PROGRESS_EVERY, RUN_TIMEOUT, Runner, _LOCK, _note, _status, pinned
from .git_ops import prepare_worktree, remove_worktree


RESUME_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def resume_id(env: dict | None = None) -> str | None:
    """The Kiro session to continue (`COVEN_RESUME_ID` in this run's env, set per task and witch by the host), else None.
    Never the host's own environment: one id there would make every witch of every task resume the same session.
    A malformed id is refused."""
    value = ((env or {}).get("COVEN_RESUME_ID") or "").strip()
    if not value:
        return None
    if not RESUME_ID.match(value):
        raise HostError("COVEN_RESUME_ID must be a session id (letters, digits, . _ : -), up to 128 characters")
    return value


def agent_command(agent: str, prompt: str, trust: str, resume: str | None = None) -> list[str]:
    """The one kiro-cli command line of a host run. --sandbox (COVEN_SANDBOX=1, default off), --model and --effort
    come before --agent; `--resume-id <id>` (only when given) too; the prompt is last. The host's own commit, merge and push run as host subprocesses, not here."""
    command = ["kiro-cli", "chat", "--no-interactive", "--agent-engine", "v3", "--trust-workspace", f"--trust-tools={trust}",
               "--output-format", "stream-json"]
    if os.environ.get("COVEN_SANDBOX") == "1":
        command.append("--sandbox")
    for flag, name in (("--model", "MODEL"), ("--effort", "EFFORT")):
        value = pinned(name, agent)
        if value:
            command += [flag, value]
    if resume:
        command += ["--resume-id", resume]
    return command + ["--agent", agent, prompt]


CLI_RETRIES = 2          # a run that failed before it did anything, for a reason outside the task, is tried again


CLI_BACKOFF = (10, 30)   # seconds before each retry


TRANSIENT_CLI = re.compile(r"timed? ?out|throttl|rate.?limit|too many requests|econnreset|connection (?:reset|refused|closed|error)|"
                           r"network|temporar|unavailable|\b50[0234]\b|internal server error|try again", re.I)


RESUME_GONE = re.compile(r"(?:session|conversation)[^.]{0,40}(?:not found|does not exist|unknown|invalid)|no (?:such )?(?:session|conversation)", re.I)


SESSIONS_FILE = "sessions.json"


SESSION_DAYS = 7         # a witch's session for a task is resumed for this long after its last run


def _sessions(root: Path) -> dict:
    try:
        data = json.loads((config.state_dir(root) / SESSIONS_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def session_for(root: Path, ref: str, agent: str) -> str | None:
    """The Kiro session of `agent`'s last run on `ref`, to resume (the witch remembers the task across runs and restarts)."""
    seen = _sessions(root).get(f"{ref}|{agent}") or {}
    if not seen.get("id") or time.time() - float(seen.get("at") or 0) > SESSION_DAYS * 86400:
        return None
    return str(seen["id"])


def remember_session(root: Path, ref: str, agent: str, sid: str | None) -> None:
    """Keep the run's session for the next run of this witch on this task. A file of its own: Retry forgets the record, not this."""
    if not sid or not ref or ref.startswith("chat#"):
        return
    with _LOCK:
        data = _sessions(root)
        data[f"{ref}|{agent}"] = {"id": sid, "at": time.time()}
        cutoff = time.time() - SESSION_DAYS * 86400
        data = {k: v for k, v in data.items() if float((v or {}).get("at") or 0) >= cutoff}
        path = config.state_dir(root) / SESSIONS_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
            temporary.replace(path)
        except OSError:
            pass


def forget_sessions(root: Path, ref: str) -> None:
    """A finished task's sessions are not resumed again."""
    with _LOCK:
        data = _sessions(root)
        keep = {k: v for k, v in data.items() if not k.startswith(f"{ref}|")}
        if keep != data:
            try:
                (config.state_dir(root) / SESSIONS_FILE).write_text(json.dumps(keep, indent=1) + "\n", encoding="utf-8")
            except OSError:
                pass


def _did_something(stream: str) -> bool:
    """Whether the run got as far as a tool call (a retry then could repeat work): only an empty start is retried."""
    return '"tool_call"' in stream or '"toolCall"' in stream or '"tool_call_update"' in stream


def run_agent(cwd: Path, agent: str, prompt: str, env: dict, timeout: int = RUN_TIMEOUT, sleep=time.sleep) -> tuple[str | None, str | None]:
    """One headless Kiro run as `agent`, trusting only the tools its kind needs.

    It resumes the witch's own session for this task when the host gives one (COVEN_RESUME_ID), and starts fresh once if
    that session is gone. A failure says what kiro-cli printed on stderr; one that happened before any tool call, for a
    reason outside the task (network, throttling, a 5xx), is tried again CLI_RETRIES times."""
    # A consultation answer is read-only whatever the witch's kind (the Dev answering about the code changes nothing).
    kind = agents.kind(agent)
    if env.get("COVEN_READ_ONLY") == "1" and kind == "build":
        kind = "think"
    trust = os.environ.get(f"COVEN_TRUST_{kind.upper()}", agents.TRUST[kind])
    resume = resume_id(env)
    run_env = {**os.environ, **env}
    run_env.pop("COVEN_RESUME_ID", None)  # kiro-cli does not read it; the flag carries the session
    ref, root = env.get("COVEN_TASK"), env.get("COVEN_ROOT")
    on_step = None
    if ref and root and not ref.startswith("chat#"):
        def on_step(line: str) -> None:
            _status(Path(root), ref, "working", agent, step=redact.redact_text(line)[:PROGRESS_CHARS])
    retries = 0
    while True:
        tail: list[str] = []
        command = agent_command(agent, prompt, trust, resume)
        try:
            out = council.stream_run(command, cwd, run_env, timeout, on_step, PROGRESS_EVERY, stderr=tail)
        except FileNotFoundError:
            return None, "kiro-cli is not installed on this host"
        except subprocess.TimeoutExpired:
            return None, f"no result within {timeout} s"
        if ref and root:
            remember_session(Path(root), ref, agent, council.session_id(out))
        text, error = council.final_text(out)
        if text or not error:
            return text, error
        said = redact.redact_text(tail[0]) if tail and tail[0] else ""
        if resume and RESUME_GONE.search(f"{error} {said}"):
            resume = None  # the session is gone (cleaned up, another machine): the run starts fresh, once
            continue
        if retries < CLI_RETRIES and not _did_something(out) and TRANSIENT_CLI.search(f"{error} {said}"):
            sleep(CLI_BACKOFF[min(retries, len(CLI_BACKOFF) - 1)])
            retries += 1
            continue
        return None, (f"{error}; kiro-cli said: {said}" if said else error)[:400]


CLOUD_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


CLOUD_POLL = 15


def cloud_wait() -> float:
    """How long a host waits for a Kiro Web branch to appear on origin (`COVEN_CLOUD_WAIT`, seconds, default 600)."""
    try:
        return max(0.0, float(os.environ.get("COVEN_CLOUD_WAIT") or 600))
    except ValueError:
        return 600.0


NO_PROVIDER = "requires a connected source provider"


def cloud_role_prompt(agent: str, prompt: str) -> str:
    """Kiro Web resolves `--agent` before it clones the repository, so a repository agent is never found (spike 2026-11-14).

    The session runs without `--agent`; the prompt names the witch and points at her file instead."""
    who = agents.info(agent)
    return "\n".join([f"Act as {who['label']}: read .kiro/agents/{agent}.json in this repository and follow the instructions in its \"prompt\" field,",
                      "including its hard constraints. Then do the following.", "", prompt])


def run_cloud_agent(repo: str, local: Runner = run_agent) -> Runner:
    """A runner that hands `build` agents to Kiro Web: a cloud session (`kiro-cli chat --cloud`) on the GitHub repository `repo`.

    The session works in Kiro's sandbox and delivers a branch through the user's source provider; Coven itself never pushes.
    Its exit code is not trusted (a session can deliver its branch and still exit 4): the host judges it by the branch.
    Agents of the other kinds answer from this machine as before, through `local`.
    """
    if not CLOUD_REPO.match(repo):
        raise HostError(f"the Kiro Web repository must be owner/name, not {repo!r}")

    def runner(cwd: Path, agent: str, prompt: str, env: dict, timeout: int = RUN_TIMEOUT) -> tuple[str | None, str | None]:
        if agents.kind(agent) != "build":
            return local(cwd, agent, prompt, env, timeout)
        command = ["kiro-cli", "chat", "--agent-engine", "v3", "--cloud", "--repo", repo, "--no-interactive", "--output-format", "stream-json"]
        resume = resume_id(env)
        if resume:
            command += ["--resume", "--resume-id", resume]
        command.append(cloud_role_prompt(agent, prompt))
        try:
            done = subprocess.run(command, cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError:
            return None, "kiro-cli is not installed on this host"
        except subprocess.TimeoutExpired:
            return None, f"no result from the Kiro Web session within {timeout} s"
        text, error = council.final_text(done.stdout or "")
        if NO_PROVIDER in f"{error or ''} {done.stderr or ''} {done.stdout or ''}":
            return None, ("Kiro Web needs a connected source provider: connect GitHub at https://app.kiro.dev/settings/general, "
                          "then retry the task")
        return text, error

    runner.cloud = True  # type: ignore[attr-defined]
    return runner


def wait_for_branch(root: Path, branch: str, wait: float | None = None, poll: float = CLOUD_POLL,
                    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                    not_at: str | None = None) -> bool:
    """True once `branch` is on origin (`git ls-remote`), and not still at `not_at`, within `wait` seconds."""
    deadline = clock() + (cloud_wait() if wait is None else max(0.0, wait))
    while True:
        found = work.git_run(root, "ls-remote", "--exit-code", "--heads", config.remote(root), branch, timeout=work.GIT_NETWORK_TIMEOUT)
        if found.returncode == 0 and found.stdout.strip() and found.stdout.split()[0] != not_at:
            return True
        if clock() >= deadline:
            return False
        sleep(min(poll, max(0.0, deadline - clock())))


# ---------------------------------------------------------------- consultation


def consulting(root: Path, ref: str, asker: str, runner: Runner, depth: int = 0) -> Runner:
    """`runner`, with consultation: when the witch's reply ends in an ask, the host asks the owner and runs her again (spec witch-collaboration).

    Depth and count limits are consult.py's. Kiro Web runs are left as they are (no host in the loop)."""
    if getattr(runner, "cloud", False):
        return runner
    host = board.member(root)

    def run(cwd: Path, agent: str, prompt: str, env: dict, timeout: int = RUN_TIMEOUT) -> tuple[str | None, str | None]:
        ask_lines = consult.how_to_ask(depth, consult.used(root, ref))
        text, error = runner(cwd, agent, prompt + ask_lines, env, timeout)
        while text:
            rest, ask = consult.parse_ask(text)
            if not ask:
                return text, error
            why = consult.refusal(agent, ask, depth, consult.used(root, ref))
            if why:
                return (rest or text), error
            consult.count(root, ref)
            _note(root, f"{agents.label(agent)} asks {agents.label(ask['to'])}: {ask['question']}"[:400], agent, ref, kind="question", host_says=True)
            answer = ask_witch(root, ref, agent, ask["to"], ask["question"], runner, depth + 1, host)
            _note(root, f"{agents.label(ask['to'])} answers: {answer}"[:400], ask["to"], ref, kind="answer", host_says=True)
            prompt = consult.with_answer(prompt, ask["to"], ask["question"], answer)
            text, error = runner(cwd, agent, prompt + consult.how_to_ask(depth, consult.used(root, ref)), env, timeout)
        return text, error

    return run


def ask_witch(root: Path, ref: str, asker: str, answerer: str, question: str, runner: Runner, depth: int, host: str) -> str:
    """Run `answerer` read-only on one question. Never raises: an answer that cannot be had says why."""
    if answerer not in agents.installed(root):
        return f"unavailable: no {agents.label(answerer)} on this host; continue without her"
    path = None
    try:
        if agents.kind(answerer) == "inspect":
            path, _ = prepare_worktree(root, {"spec": "consult", "task_id": f"{ref.replace('#', '-')}-{answerer}"[:40]}, work.base_branch(root),
                                       detached=True, suffix=f"--{depth}")
        env = {**_env(root, host, answerer, ref), "COVEN_READ_ONLY": "1", "COVEN_CONSULT_DEPTH": str(depth)}
        prompt = consult.answer_prompt(asker, answerer, question, ref, depth, consult.used(root, ref))
        text, error = consulting(root, ref, answerer, runner, depth)(path or root, answerer, prompt, env, RUN_TIMEOUT)
        return council.clip(text)[: consult.MAX_ANSWER] if text else f"unavailable: {error or 'no answer'}"
    except Exception as exc:  # noqa: BLE001
        return f"unavailable: {type(exc).__name__}: {exc}"[:200]
    finally:
        if path:
            remove_worktree(root, path)


def _build_env(root: Path, host: str, agent: str, ref: str, task: dict) -> dict:
    """A build run's environment: as any run's, plus what the Dev's PreToolUse hook needs to stop a write outside the task's
    declared paths while she works (.kiro/agents/green-witch.json: `${COVEN_GUARD:-true} guard`; unset, it allows)."""
    env = _env(root, host, agent, ref)
    if task.get("paths"):
        env["COVEN_PATHS"] = json.dumps([str(p) for p in task["paths"]][:50])
        src = str(Path(__file__).resolve().parent.parent)  # this coven, whatever repository the host runs for
        env["COVEN_GUARD"] = f"env PYTHONPATH={shlex.quote(src)} {shlex.quote(sys.executable)} -m coven.cli"
    return env


def _env(root: Path, host: str, agent: str, ref: str) -> dict:
    env = {"COVEN_ROOT": str(root), "COVEN_MEMBER": host, "COVEN_HOST": host, "COVEN_AGENT": agent, "COVEN_TASK": ref}
    sid = session_for(root, ref, agent)
    if sid:
        env["COVEN_RESUME_ID"] = sid  # she continues her own session on this task: a rework, a retry, after a restart
    return env
