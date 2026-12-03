"""Doing a spec task as the Dev: run, verify, path-check, commit on a `coven/` branch, merge the base in, and say how it ended."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from .. import agents, board, config, council, events, redact, specmap, verify, work
from .common import ATTEMPTS, HostError, RUN_TIMEOUT, Runner, _forget, _lease_lost, _note, _run_stamp, _slug, _status, _stop_done, _swallowed, _update, load, marked_done, short_text, worktree_dir
from .git_ops import _drop_unused_branch, _origin_tip, prepare_worktree, remove_worktree, task_changes
from .prompts import STEP_CHARS, prompt_for
from .reviews import ask_reviews
from .runner import _build_env, _env, cloud_wait, consulting, run_agent, wait_for_branch


FAILURE_CODES = ("no_change", "verify_failed", "outside_paths", "timeout", "no_answer", "kiro_error", "cloud", "error")


FAILURE_NEXT = {
    "no_change": "The Dev ran and changed nothing. Read what she said; if the work is already in the base branch, mark the task done. "
                 "Otherwise Retry it (the next run sees the same task), or reword the task and retry.",
    "verify_failed": "Her change failed the task's own verify command. Run it yourself in the branch, then Retry, or mark the task done if the change is not needed.",
    "outside_paths": "She changed files outside the task's declared paths, so the host refused it. Widen the task's paths, or Retry and ask for a narrower change.",
    "timeout": "The run did not finish in time. Retry it; if it happens again the task is too big: split it.",
    "no_answer": "The run ended without an answer. Retry it; check that Kiro works on this host (coven doctor).",
    "kiro_error": "Kiro could not run on this host. Fix that (coven doctor), then Retry.",
    "cloud": "The Kiro Web session did not deliver a usable branch. Retry it, or run the task on a host instead.",
    "error": "The host hit an error it did not expect. Retry it; if it repeats, read the host log.",
}


def failure_code(reason: str) -> str:
    text = (reason or "").lower()
    if text.startswith(NO_CHANGE) or "changes nothing against" in text:
        return "no_change"
    if "outside the task's paths" in text:
        return "outside_paths"
    if "verify command did not pass" in text:
        return "verify_failed"
    if "no result within" in text or "timed out" in text:
        return "timeout"
    if "gave no answer" in text:
        return "no_answer"
    if "kiro-cli is not installed" in text or "kiro could not" in text:
        return "kiro_error"
    if "kiro web" in text:
        return "cloud"
    return "error"


def base_changed(root: Path, record: dict, task: dict | None) -> bool | None:
    """Whether files in the task's declared paths changed on the base branch since the host started it: a hint that the work landed another way."""
    paths = [p for p in ((task or record.get("plan_task") or {}).get("paths") or []) if isinstance(p, str)]
    since, base = record.get("started_at"), record.get("base")
    if not (paths and since and base):
        return None
    try:
        out = work._git(root, "log", f"--since={since}", "--format=%h", base, "--", *paths, check=False)
    except Exception as exc:  # noqa: BLE001
        _swallowed("base_changed", exc, None)
        return None
    return bool(out.strip())


def failure_facts(root: Path, ref: str, agent: str, reason: str, task: dict | None = None) -> dict:
    """What a person needs to understand a failed task, as short redacted facts (contract: task_status `failure`).

    Everything here is the host's own measurement, except `said`: the last words of the agent's run, clipped, like a note."""
    record = load(root).get(ref) or {}
    task = task or record.get("plan_task") or specmap.load(root).get(ref)
    code = failure_code(reason)
    steps = [s for s in record.get("steps") or [] if isinstance(s, list) and len(s) == 2 and isinstance(s[1], (int, float))]
    facts: dict = {"cause": code, "summary": redact.redact_text(" ".join((reason or "").split()))[:200], "attempts": len(steps),
                   "seconds": round(sum(s[1] for s in steps), 1), "next": FAILURE_NEXT[code]}
    if code == "verify_failed":
        facts["verify"] = "failed"
    elif code == "no_change":
        facts["verify"] = "failed" if "did not pass on the unchanged" in (reason or "") else ("none" if "declares no" in (reason or "") else None)
        facts = {k: v for k, v in facts.items() if v is not None}
        changed = base_changed(root, record, task)
        if changed is not None:
            facts["base_changed"] = changed
            if changed:
                facts["next"] = ("The Dev changed nothing, and files in this task's paths have changed on the base branch since it started: "
                                 "the work may already be there. Check, then mark the task done; otherwise Retry.")
    elif code == "outside_paths":
        listed = re.search(r"\):\s*(.+?)(?:\.\s*Undo.*)?$", reason or "")
        if listed:
            facts["outside_paths"] = [redact.redact_text(x.strip())[:200] for x in listed.group(1).split(",") if x.strip()][:5]
    said = " ".join(str(record.get("said") or "").split())
    if said:
        facts["said"] = redact.redact_text(said)[:300]
    return facts


def _fail(root: Path, ref: str, agent: str, reason: str) -> dict:
    """The agent could not finish: say so on the board, let go of the task, keep the record so it is not retried blindly.

    Kiro's models being down is not the task's failure: the task goes back to the queue, no note, and the host pauses."""
    if council.kiro_down(reason):
        work._release_quietly(root, ref, "Kiro unavailable")
        record = load(root).get(ref) or {}
        if not record.get("commits"):  # nothing built yet: start clean next time
            remove_worktree(root, record.get("worktree"))
            _drop_unused_branch(root, record)
            _forget(root, ref)
            _status(root, ref, "queued", agent, "Kiro models were unavailable; queued again")
        else:  # a rework of a branch that has commits: the branch stays submitted, the rework comes again with the next feedback
            _update(root, ref, state="submitted", error=None)
            _status(root, ref, "submitted", agent, "Kiro models were unavailable; the rework waits")
        return {"action": "paused", "task": ref, "agent": agent, "error": reason}
    work._release_quietly(root, ref, f"{agent} failed")
    _note(root, f"{agents.label(agent)} could not finish {ref}: {reason}"[:400], agent, ref, kind="question", host_says=True)
    try:
        failure = failure_facts(root, ref, agent, reason)
    except Exception as exc:  # noqa: BLE001 - the explanation is a courtesy; the failure is reported without it
        _swallowed("_fail", exc, ref)
        failure = None
    record = _update(root, ref, state="failed", error=reason[:300], finished_at=events.now_iso(), failure=failure)
    _status(root, ref, "failed", agent, reason, failure=failure)
    return {"action": "failed", "task": ref, "agent": agent, "error": reason}


def _timed(root: Path, ref: str, runner: Runner, feedback: list[dict] | None) -> Runner:
    """The runner, keeping how long each run took in the host record (local only; it never goes to the cloud)."""
    if feedback:
        _update(root, ref, reworks=((load(root).get(ref) or {}).get("reworks") or 0) + 1)

    def timed(cwd: Path, agent: str, prompt: str, env: dict, timeout: int = RUN_TIMEOUT):
        started = time.monotonic()
        try:
            return runner(cwd, agent, prompt, env, timeout)
        finally:
            steps = list((load(root).get(ref) or {}).get("steps") or [])
            steps.append([agent, round(time.monotonic() - started, 1)])
            _update(root, ref, steps=steps[-50:])
    if hasattr(runner, "cloud"):
        timed.cloud = runner.cloud
    return timed


def stall_report(ref: str, record: dict) -> str | None:
    """One log line: the run that took longest and the rework count. Redacted."""
    steps = [s for s in record.get("steps") or [] if isinstance(s, list) and len(s) == 2 and isinstance(s[1], (int, float))]
    if not steps:
        return None
    agent, seconds = max(steps, key=lambda s: s[1])
    line = f"host: {ref} done; longest step {agent} {seconds} s of {len(steps)} run(s); {record.get('reworks') or 0} rework(s)"
    return redact.redact_text(line)[:STEP_CHARS]


def execute(root: Path, task: dict, agent: str, runner: Runner = run_agent, feedback: list[dict] | None = None,
            notes: list[dict] | None = None, base: str | None = None) -> dict:
    """Run `agent` on `task` (already claimed for it) and settle the result. Never raises."""
    ref = f"{task['spec']}#{task['task_id']}"
    host = board.member(root)
    kind = agents.kind(agent)
    runner = _timed(root, ref, consulting(root, ref, agent, runner), feedback)
    _status(root, ref, "working", agent, "reworking after feedback" if feedback else None)
    try:
        base = base or (load(root).get(ref) or {}).get("base") or work.base_branch(root)
        if kind == "build":
            build = _build_cloud if getattr(runner, "cloud", False) else _build
            result = build(root, task, agent, host, base, runner, feedback, notes)
            if result["action"] == "submitted":
                # Every build is reviewed: a rework starts the next round (its reviewers see the new commits).
                record = load(root).get(ref) or {}
                round_ = (record.get("review_round") or 0) + 1 if result.get("rework") else 1
                result["reviews"] = ask_reviews(root, task, result["branch"], round_)
            return result
        if kind == "inspect":
            path, _branch = prepare_worktree(root, task, base, detached=True, suffix=f"--{agent}")
            try:
                text, error = runner(path, agent, prompt_for(task, agent, host, notes), _env(root, host, agent, ref), RUN_TIMEOUT)
            finally:
                remove_worktree(root, path)
        else:
            text, error = runner(root, agent, prompt_for(task, agent, host, notes), _env(root, host, agent, ref), RUN_TIMEOUT)
        if not text:
            return _fail(root, ref, agent, error or "the run gave no answer")
        answer = council.clip(text)
        _note(root, answer, agent, ref)
        _update(root, ref, state="answered", finished_at=events.now_iso(), answer=answer)
        _status(root, ref, "answered", agent, answer)
        return {"action": "answered", "task": ref, "agent": agent, "answer": answer}
    except (work.WorkError, HostError, OSError) as exc:
        return _fail(root, ref, agent, str(exc)[:300])
    except Exception as exc:  # noqa: BLE001 - a crashed run must not take the host down
        return _fail(root, ref, agent, f"{type(exc).__name__}: {exc}"[:300])


OUTCOME = re.compile(r"^\s*(NEEDS|SPLIT):\s*(.*)$", re.I | re.M)


MAX_OUTCOMES = 2      # a third NEEDS/SPLIT on one subtask holds it for a person


def outcome_of(text: str | None) -> tuple[str | None, str]:
    """('needs' | 'split' | None, the text) from the last line of a dev-team witch's answer: `NEEDS: ...` or `SPLIT: ...`."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    found = OUTCOME.match(lines[-1]) if lines else None
    if not found:
        return None, ""
    return found.group(1).lower(), " ".join(found.group(2).split())[:400]


WANT_PATHS = re.compile(r"^\s*paths?\s*:\s*(.+?)(?:\s+[—–-]\s+.*)?$", re.I)


def wanted_paths(text: str) -> list[str]:
    """The paths a `NEEDS: paths: a, b — why` asks for: at most 5, repo-relative and narrow (as a plan's), else none."""
    found = WANT_PATHS.match(text or "")
    if not found:
        return []
    out = []
    for raw in re.split(r"[,\s]+", found.group(1)):
        path = raw.strip().strip("`'\"")
        if not path or path in ("*", "**", "**/*", ".", "./", "/") or path.startswith(("/", "~")) or ".." in path.split("/") or len(path) > 200:
            continue
        if path not in out:
            out.append(path)
    return out[:5]


def _send_outcome(root: Path, ref: str, state: str, agent: str, **fields) -> None:
    """Tell the board a run ended in an outcome (contract: task_status needs_clarification, needs_split, held). A courtesy."""
    try:
        payload = {"task": ref, "state": state, "agent": agent, **{k: v for k, v in fields.items() if v}, **_run_stamp(ref)}
        payload["host_id"] = config.host_id(root)
        board._member_event(root, "task_status", {k: v for k, v in payload.items() if v is not None})
    except Exception as exc:  # noqa: BLE001
        _swallowed("_send_outcome", exc, ref)


def _chat_reply(root: Path, source: str | None, agent: str, text: str, kind: str = "answer") -> None:
    """Say a question, split or hold in the chat, as a reply to the message the task came from. A courtesy: no origin, no reply."""
    if not source:
        return
    try:
        board.answer(root, source, text[:400], role=agent, kind=kind)
    except Exception as exc:  # noqa: BLE001
        _swallowed("_chat_reply", exc, source)


def _settle_outcome(root: Path, ref: str, agent: str, host: str, kind: str, body: str, source: str | None = None) -> dict:
    """The witch asked a question or asked to split: record it, keep the worktree, stop the attempts. A third one holds the task."""
    text = short_text(redact.redact_text(body), 400)
    count = int((load(root).get(ref) or {}).get("outcomes") or 0) + 1
    work._release_quietly(root, ref, f"{agent} ended with {kind}")
    if count > MAX_OUTCOMES:
        why = short_text(f"held after {count} outcomes; the last: {text}", 400)
        _update(root, ref, state="held", outcomes=count, error=None, finished_at=events.now_iso())
        _send_outcome(root, ref, "held", agent, detail=why[:200])
        _note(root, f"{agents.label(agent)} on {host}: {ref} {why}", agent, ref, kind="question", host_says=True)
        _chat_reply(root, source, agent, f"{agents.label(agent)} on {host}: {ref} {why}", kind="answer")
        return {"action": "held", "task": ref, "agent": agent, "why": why, "outcomes": count}
    state = "needs_clarification" if kind == "needs" else "needs_split"
    field = "question" if kind == "needs" else "pieces"
    wanted = wanted_paths(text) if kind == "needs" else []
    _update(root, ref, state=state, outcomes=count, **{field: text}, want_paths=wanted, error=None, finished_at=events.now_iso())
    _send_outcome(root, ref, state, agent, **{field: text}, **({"want_paths": wanted} if wanted else {}))
    label = "asks" if kind == "needs" else "proposes to split it into"
    _note(root, f"{agents.label(agent)} on {host} {label}: {text}", agent, ref, kind="question", host_says=True)
    _chat_reply(root, source, agent, f"{agents.label(agent)} on {host} {label}: {text}", kind="answer")
    return {"action": state, "task": ref, "agent": agent, field: text, "outcomes": count}


def _build(root: Path, task: dict, agent: str, host: str, base: str, runner: Runner, feedback, notes) -> dict:
    ref = f"{task['spec']}#{task['task_id']}"
    if base.startswith("coven/"):
        raise HostError(f"the working copy is on task branch {base}: switch it to the base branch")
    path, branch = prepare_worktree(root, task, base)
    first = not (load(root).get(ref) or {}).get("commits")
    _update(root, ref, task=ref, agent=agent, kind="build", state="running", branch=branch, worktree=str(path), base=base,
            started_at=(load(root).get(ref) or {}).get("started_at") or events.now_iso(), error=None)
    problem = None
    conflicts: list[str] = []
    if not first:
        state, conflicts = merge_base(path, task, base)
        if state == "outside":
            return _hold_conflict(root, ref, agent, host, base, conflicts)
        if state == "conflict":
            tried = (load(root).get(ref) or {}).get("conflict_updates") or 0
            if tried >= MAX_CONFLICT_UPDATES:  # the third conflict opens no task: a person resolves it
                _abort_merge(path, conflicts)
                return _hold_conflict_cap(root, ref, agent, host, base, conflicts, tried)
            _update(root, ref, conflict_updates=tried + 1)
    for attempt in range(ATTEMPTS):
        text, error = runner(path, agent, prompt_for(task, agent, host, notes, feedback, problem, conflicts=conflicts),
                             _build_env(root, host, agent, ref, task), RUN_TIMEOUT)
        _update(root, ref, said=council.clip(text, 300) if text else None)  # kept locally; a failure sends it, clipped and redacted
        if error and not text:
            _abort_merge(path, conflicts)
            return _fail(root, ref, agent, error)
        kind, body = outcome_of(text)
        if kind:
            _abort_merge(path, conflicts)
            return _settle_outcome(root, ref, agent, host, kind, body, task.get("source"))
        if conflicts:
            done, problem = submit_merge(root, task, agent, host, path, branch, base, conflicts)
        else:
            done, problem = submit_checked(root, task, agent, host, path, branch, first, run_ok=not error)
        if done:
            return done
    _abort_merge(path, conflicts)
    return _fail(root, ref, agent, problem or "no change")


_MARKER = re.compile(r"^(<{7}( |$)|={7}$|>{7}( |$))", re.M)


_GIT_ID = ("-c", "user.name=coven", "-c", "user.email=coven@localhost")


def merge_base(path: Path, task: dict, base: str) -> tuple[str, list[str]]:
    """Start merging `base` into the task's branch in its worktree (a merge: no rebase, no force).

    Returns ("current", []) when the branch already holds the base; ("merged", []) when it merged cleanly (the host
    committed it); ("conflict", files) with the merge left open for the Dev when every conflicted file is inside the
    task's paths; ("outside", files) after aborting when one is not (a person resolves it)."""
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, "HEAD"], cwd=path, capture_output=True, check=False).returncode == 0:
        return "current", []
    done = subprocess.run(["git", *_GIT_ID, "merge", "--no-ff", "--no-commit", base], cwd=path, capture_output=True, text=True, check=False)
    conflicted = sorted(work._git(path, "diff", "--name-only", "--diff-filter=U", check=False).splitlines())
    if done.returncode == 0 and not conflicted:
        work._git(path, *_GIT_ID, "commit", "--no-edit", "-m", f"Merge {base} into {work.branch_for(task)}")
        return "merged", []
    if not conflicted:  # the merge could not start at all (not a conflict): leave the branch as it was
        work._git(path, "merge", "--abort", check=False)
        return "current", []
    if any(not specmap.covers(task, f) for f in conflicted):
        work._git(path, "merge", "--abort", check=False)
        return "outside", conflicted
    return "conflict", conflicted


def _abort_merge(path: Path, conflicts: list[str]) -> None:
    if conflicts:
        work._git(path, "merge", "--abort", check=False)


def _hold_conflict(root: Path, ref: str, agent: str, host: str, base: str, files: list[str]) -> dict:
    """The merge conflicts outside the task's paths: the Dev may not touch those files, so a person resolves it."""
    work._release_quietly(root, ref, "merge conflict outside the paths")
    why = short_text(f"merging {base} conflicts in files outside the task's paths: {', '.join(files[:8])}; a person resolves it", 400)
    _update(root, ref, state="held", error=None, finished_at=events.now_iso())
    _send_outcome(root, ref, "held", agent, detail=why[:200])
    _note(root, f"{agents.label(agent)} on {host}: {ref} {why}", agent, ref, kind="question", host_says=True)
    return {"action": "held", "task": ref, "agent": agent, "why": why, "conflicts": files}


MAX_CONFLICT_UPDATES = 2  # conflict-update attempts per branch ref; then the branch waits for a person


def _hold_conflict_cap(root: Path, ref: str, agent: str, host: str, base: str, files: list[str], tried: int) -> dict:
    """The base conflicted with this branch after `tried` update attempts: hold the branch for a person, say so once."""
    work._release_quietly(root, ref, "conflict-update attempts used up")
    why = short_text(f"merging {base} conflicted again after {tried} update attempts (in {', '.join(files[:8])}); a person resolves it", 400)
    first = (load(root).get(ref) or {}).get("conflict_hold") != why
    _update(root, ref, state="held", error=None, conflict_hold=why, finished_at=events.now_iso())
    if first:
        _send_outcome(root, ref, "held", agent, detail=why[:200])
        _note(root, f"{agents.label(agent)} on {host}: {ref} {why}", agent, ref, kind="question", host_says=True)
    return {"action": "held", "task": ref, "agent": agent, "why": why, "conflicts": files}


def submit_merge(root: Path, task: dict, agent: str, host: str, path: Path, branch: str, base: str,
                 conflicts: list[str]) -> tuple[dict | None, str | None]:
    """The host's checks on a resolved merge, then its commit: nothing unmerged, no markers, every changed file inside the
    paths (or a file the merge itself brought), verify passes. The Dev never commits; the host does."""
    ref = f"{task['spec']}#{task['task_id']}"
    left = work._git(path, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
    marked = [f for f in conflicts if (path / f).is_file() and _MARKER.search((path / f).read_text(errors="replace"))]
    if marked or [f for f in conflicts if not (path / f).exists() and f in left]:
        return None, f"conflict markers remain in: {', '.join(sorted({*marked, *left})[:8])}. Resolve them"
    touched = [f for f in task_changes(root, path, task) if f not in conflicts and f not in work._git(path, "diff", "--cached", "--name-only", check=False).splitlines()]
    outside = [f for f in touched if not specmap.covers(task, f)]
    if outside:
        return None, (f"files outside the task's paths ({', '.join(task.get('paths') or []) or 'none declared'}): {', '.join(outside[:8])}. "
                      "Undo those changes")
    log = config.coven_dir(root) / "data" / f"verify-{task['spec']}-{task['task_id']}.log"
    result = verify.run(path, task, log, timeout=600)
    if result["status"] != "pass":
        return None, f"the task's verify command did not pass ({result['status']}: {result.get('reason') or 'exit ' + str(result['exit_code'])}); see {log.name}"
    lost = _lease_lost(root, ref)
    if lost:
        return lost, None
    work._git(path, "add", "--", *conflicts, *touched)
    work._git(path, *_GIT_ID, "commit", "--no-edit", "-m", f"Merge {base} into {branch}", "-m",
              f"Coven task {ref}, conflicts in {', '.join(conflicts[:8])} resolved by {agents.label(agent)} on {host}; verify passed: {task.get('verify')}")
    sha = work._git(path, "rev-parse", "--short", "HEAD")
    record = load(root).get(ref) or {}
    _update(root, ref, state="submitted", submitted_at=events.now_iso(), commits=[*(record.get("commits") or []), sha], error=None)
    _status(root, ref, "submitted", agent, f"{branch} at {sha}, merged {base}, {len(conflicts)} conflict(s) resolved, verify passed", branch=branch)
    _note(root, f"Ready for review: {ref} {task.get('title') or ''}. {agents.label(agent)} on {host}: merged {base} into {branch} at {sha}, "
                f"resolved {', '.join(conflicts[:6])} (local, not pushed). Verify passed."[:400], agent, ref, kind="review-wanted")
    return {"action": "submitted", "task": ref, "agent": agent, "branch": branch, "commit": sha, "files": conflicts, "rework": True, "merged_base": base}, None


NO_CHANGE = "nothing changed in the checkout"


EMPTY_WHY = {
    "allow_empty_diff": "the task allows finishing with no change, and its verify passes",
    "sweep": "a sweep whose verify passes after a clean run: nothing to fix",
    "delegated": "every task it delegated is done",
}


def _not_done(root: Path, refs: list[str]) -> list[str] | None:
    """The refs among `refs` that are not done yet (board: done or merged; tasks.md: ticked). None: the board is unreachable."""
    try:
        view = board.read(root) or {}
    except Exception as exc:  # noqa: BLE001
        _swallowed("_not_done", exc, None)
        return None
    done = {f"{s.get('spec')}#{t.get('task_id')}" for s in view.get("specs") or [] for t in s.get("tasks") or []
            if t.get("doer_state") == "done" or t.get("merged") or t.get("status") == "completed"}
    done |= {ref for ref, t in specmap.load(root).items() if t.get("done")}
    return [ref for ref in refs if ref not in done]


def empty_checkout(root: Path, task: dict, path: Path, run_ok: bool | None = None) -> tuple[str | None, str]:
    """Whether a first build that changed nothing is a valid result: (why, "") when it is, (None, the problem) when not.

    - `_Delegated:_` council tasks: valid only when every one of them is done or merged (C). It decides alone: a task
      that names its delegates is never finished by the flag while one of them is still open.
    - a sweep's title ("Sweep leftovers", "fix only what verify flags"): valid after a run that reported no error (B);
    - `allow_empty_diff` (`_AllowEmpty: true_`, a parent task) (A).
    A and B also need the task's `_Verify:_` to pass on the unchanged checkout: "nothing to fix" is what verify says,
    never the model. Anything else is the build that was expected to change code, and stays refused.
    """
    ref = f"{task['spec']}#{task['task_id']}"
    delegated = [r for r in task.get("delegated") or [] if r != ref]
    if delegated:
        still = _not_done(root, delegated)
        if still is None:
            return None, f"{NO_CHANGE}; the board could not be read to check its delegated tasks ({', '.join(delegated[:6])})"
        if still:
            return None, f"{NO_CHANGE}; its delegated tasks are not done yet: {', '.join(still[:6])}"
        return "delegated", ""
    if specmap.is_sweep(task.get("title")):
        if not run_ok:
            return None, f"{NO_CHANGE}; a sweep finishes with no change only after a run that reported no error"
        why = "sweep"
    elif task.get("allow_empty_diff"):
        why = "allow_empty_diff"
    else:
        return None, NO_CHANGE
    if not task.get("verify"):
        return None, f"{NO_CHANGE}; the task declares no `_Verify:_`, so the host cannot confirm there is nothing to change"
    log = config.coven_dir(root) / "data" / f"verify-{task['spec']}-{task['task_id']}.log"
    result = verify.run(path, task, log, timeout=600)
    if result["status"] != "pass":
        return None, (f"{NO_CHANGE}, and the task's verify command did not pass on the unchanged checkout "
                      f"({result['status']}: {result.get('reason') or 'exit ' + str(result['exit_code'])}); fix what it flags. See {log.name}")
    return why, ""


def _settle_empty(root: Path, task: dict, agent: str, host: str, path: Path, branch: str | None, why: str) -> dict:
    """A valid no-op: no commit, no review. The doer's word is `answered` (only people say done): the task waits in review
    for a person's Mark done, which frees the claim; it is not failed, so it never reads as blocked."""
    ref = f"{task['spec']}#{task['task_id']}"
    lost = _lease_lost(root, ref)
    if lost:
        return lost
    detail = f"no change needed: {EMPTY_WHY[why]}. Mark it done on the board"
    remove_worktree(root, path)
    _drop_unused_branch(root, {"branch": branch, "commits": []})
    _update(root, ref, state="answered", finished_at=events.now_iso(), answer=detail, no_change=why, worktree=None, branch=None, error=None)
    _note(root, f"{agents.label(agent)} on {host} finished {ref} with {detail}."[:400], agent, ref, kind="note", host_says=True)
    _status(root, ref, "answered", agent, detail)
    return {"action": "answered", "task": ref, "agent": agent, "answer": detail, "no_change": why,
            "log": f"host: {ref} completed with no diff required ({why})"}


def submit_checked(root: Path, task: dict, agent: str, host: str, path: Path, branch: str, first: bool,
                   run_ok: bool | None = None) -> tuple[dict | None, str | None]:
    """The host's checks on a build's worktree (paths, verify, lease), then the tick and the commit.

    `run_ok`: the Dev's run reported no error (None: no run, as in a recheck).
    Returns (the submitted or failed result, None) or (None, the problem to give the Dev for another try)."""
    ref = f"{task['spec']}#{task['task_id']}"
    files = task_changes(root, path, task)
    if not files:
        if not first:  # a rework that changed nothing: the branch's commits still wait for the feedback
            return None, NO_CHANGE
        why, problem = empty_checkout(root, task, path, run_ok)
        if why:
            return _settle_empty(root, task, agent, host, path, branch, why), None
        return None, problem
    outside = [p for p in files if not specmap.covers(task, p)]
    if outside:
        return None, (f"files outside the task's paths ({', '.join(task.get('paths') or []) or 'none declared'}): {', '.join(outside[:8])}. "
                      "Undo those changes")
    log = config.coven_dir(root) / "data" / f"verify-{task['spec']}-{task['task_id']}.log"
    result = verify.run(path, task, log, timeout=600)
    if result["status"] != "pass":
        return None, f"the task's verify command did not pass ({result['status']}: {result.get('reason') or 'exit ' + str(result['exit_code'])}); see {log.name}"
    lost = _lease_lost(root, ref)
    if lost:
        return lost, None
    if marked_done(root, ref):
        return _stop_done(root, task, agent, branch, path), None
    record = load(root).get(ref) or {}
    rounds = len(record.get("commits") or []) + 1
    title = f"coven: {ref} {task.get('title') or ''}".strip() + ("" if rounds == 1 else f" (rework {rounds - 1})")
    # The doer says the task is finished: tick it in the spec, on the task's branch. Merging the branch is what makes it done.
    spec_file = path / ".kiro" / "specs" / str(task["spec"]) / "tasks.md"
    if specmap.tick(spec_file, task):
        files = sorted({*files, spec_file.relative_to(path).as_posix()})
    work._git(path, "add", "--", *files)
    work._git(path, "-c", "user.name=coven", "-c", "user.email=coven@localhost", "commit", "-m", title, "-m",
              f"Coven task {ref}, verify passed: {task.get('verify')}\nAgent: {agents.label(agent)}\nHost: {host}")
    sha = work._git(path, "rev-parse", "--short", "HEAD")
    _update(root, ref, state="submitted", submitted_at=events.now_iso(), commits=[*(record.get("commits") or []), sha], error=None)
    _status(root, ref, "submitted", agent, f"{branch} at {sha}, {len(files)} file(s), verify passed", branch=branch)
    _note(root, f"Ready for review: {ref} {task.get('title') or ''}. {agents.label(agent)} on {host}: branch {branch} at {sha} "
                f"(local, not pushed). Verify passed. Files: {', '.join(files[:8])}."[:400], agent, ref, kind="review-wanted")
    return {"action": "submitted", "task": ref, "agent": agent, "branch": branch, "commit": sha, "files": files, "rework": not first}, None


def _build_cloud(root: Path, task: dict, agent: str, host: str, base: str, runner: Runner, feedback, notes) -> dict:
    """A build run in Kiro Web: the session pushes `coven/<spec>-<task>`; the host fetches it and checks it like a local branch.

    One attempt only (a cloud run spends credits): a refused branch fails the task and a person retries it.
    """
    ref = f"{task['spec']}#{task['task_id']}"
    if base.startswith("coven/"):
        raise HostError(f"the working copy is on task branch {base}: switch it to the base branch")
    branch = work.branch_for(task)
    record = load(root).get(ref) or {}
    first = not record.get("commits")
    _update(root, ref, task=ref, agent=agent, kind="build", state="running", branch=branch, base=base, via="kiro-web",
            started_at=record.get("started_at") or events.now_iso(), error=None)
    before = _origin_tip(root, branch)  # a rework must push past this commit, not leave it as it was
    if before:
        work.git_run(root, "fetch", config.remote(root), branch, timeout=work.GIT_NETWORK_TIMEOUT)  # so the old tip is known locally
    rework = bool(record.get("commits")) and before is not None  # the branch is on origin: the session continues it
    text, error = runner(root, agent, prompt_for(task, agent, host, notes, feedback, cloud_base=base, continue_branch=rework),
                         _env(root, host, agent, ref), RUN_TIMEOUT)
    if error and "source provider" in error:
        return _fail(root, ref, agent, error)  # nothing can arrive: say how to fix it, once
    # The exit code does not decide (a session can push its branch and still exit with an error): the branch on origin does.
    if not wait_for_branch(root, branch, not_at=before):
        if before:
            return _fail(root, ref, agent, f"Kiro Web pushed nothing new to {branch} within {cloud_wait():.0f} s: the tip is still {before[:7]}" + (f" ({error})" if error else ""))
        return _fail(root, ref, agent, f"Kiro Web did not push {branch} to origin within {cloud_wait():.0f} s" + (f" ({error})" if error else ""))
    fetched = work.git_run(root, "fetch", config.remote(root), branch, timeout=work.GIT_NETWORK_TIMEOUT)
    if fetched.returncode != 0:
        return _fail(root, ref, agent, f"Kiro Web did not push {branch} to origin: {(fetched.stderr or fetched.stdout).strip()[:200]}")
    tip = work._git(root, "rev-parse", "FETCH_HEAD")
    if before and tip == before:
        return _fail(root, ref, agent, f"Kiro Web pushed nothing new to {branch}: the tip is still {tip[:7]}")
    if before and subprocess.run(["git", "merge-base", "--is-ancestor", before, tip], cwd=root, capture_output=True, check=False).returncode != 0:
        return _fail(root, ref, agent, f"{branch} was rewritten: the new tip {tip[:7]} does not descend from the earlier tip {before[:7]}")
    if any(c and tip.startswith(c) for c in (load(root).get(ref) or {}).get("commits") or []):
        return _fail(root, ref, agent, f"{branch} is at {tip[:7]}, a commit already submitted for this task")
    files = sorted(f for f in work._git(root, "diff", "--name-only", f"{base}...{tip}").splitlines() if f)
    if not files:
        return _fail(root, ref, agent, f"{branch} changes nothing against {base}")
    outside = [p for p in files if not specmap.covers(task, p)]
    if outside:
        return _fail(root, ref, agent, f"files outside the task's paths ({', '.join(task.get('paths') or []) or 'none declared'}): {', '.join(outside[:8])}")
    path = worktree_dir(root, _slug(task))
    if path.exists():
        work._git(path, "reset", "--hard", tip)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        work._git(root, "worktree", "add", "-B", branch, str(path), tip)
    log = config.coven_dir(root) / "data" / f"verify-{task['spec']}-{task['task_id']}.log"
    result = verify.run(path, task, log, timeout=600)
    if result["status"] != "pass":
        return _fail(root, ref, agent, f"the task's verify command did not pass on {branch} ({result['status']}: "
                                         f"{result.get('reason') or 'exit ' + str(result['exit_code'])}); see {log.name}")
    lost = _lease_lost(root, ref)
    if lost:
        return lost
    if marked_done(root, ref):
        return _stop_done(root, task, agent, branch, path)
    sha = work._git(path, "rev-parse", "--short", "HEAD")
    _update(root, ref, state="submitted", worktree=str(path), submitted_at=events.now_iso(), commits=[*(record.get("commits") or []), sha], error=None)
    _status(root, ref, "submitted", agent, f"{branch} at {sha} from Kiro Web, {len(files)} file(s), verify passed", branch=branch)
    _note(root, f"Ready for review: {ref} {task.get('title') or ''}. {agents.label(agent)} in Kiro Web (host {host}): branch {branch} at {sha} "
                f"on origin. Verify passed here. Files: {', '.join(files[:8])}."[:400], agent, ref, kind="review-wanted")
    return {"action": "submitted", "task": ref, "agent": agent, "branch": branch, "commit": sha, "files": files, "rework": not first, "via": "kiro-web"}
