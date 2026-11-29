"""What a person asks of a host that is not a run: push a branch, the host's status, reconcile and retry of task records."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .. import agents, board, config, events, specmap, work
from .build import _send_outcome, submit_checked
from .common import COUNCIL_SPEC, HostError, _LOCK, _forget, _slug, _status, _swallowed, _update, load, worktree_dir
from .git_ops import _drop_unused_branch, link_dependencies, remove_worktree
from .reviews import ask_reviews


PUSHES_FILE = "pushes.json"


def _handled_pushes(root: Path) -> list[str]:
    try:
        data = json.loads((config.state_dir(root) / PUSHES_FILE).read_text(encoding="utf-8"))
        return [str(x) for x in data] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _remember_push(root: Path, request_id: str) -> None:
    """The push requests this host answered, so a request is acted on once even after a restart."""
    target = config.state_dir(root) / PUSHES_FILE
    with _LOCK:
        known = [*(x for x in _handled_pushes(root) if x != request_id), request_id][-200:]
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(known) + "\n", encoding="utf-8")
        temporary.replace(target)


def push_branch(root: Path, branch: str, held: str | None) -> tuple[bool, str]:
    """`git push origin <branch>`, for a person's push request only: a `coven/` branch this host made for that task, nothing else."""
    if not re.fullmatch(r"coven/[A-Za-z0-9._-]{1,100}", branch or ""):
        return False, "not a coven/ task branch"
    if held != branch:
        return False, f"this host does not hold {branch} for that task"
    if not work._git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
        return False, f"{branch} does not exist here"
    done = work.git_run(root, "push", config.remote(root), f"refs/heads/{branch}:refs/heads/{branch}", timeout=work.GIT_NETWORK_TIMEOUT)
    if done.returncode != 0:
        return False, (done.stderr or done.stdout).strip()[:200] or f"git push exited {done.returncode}"
    return True, f"pushed {branch} to origin"


def host_status(root: Path, can_run: list[str] | None = None, slots: int | None = None) -> dict:
    data = load(root)
    return {"host": board.member(root), "agents": can_run if can_run is not None else agents.installed(root), "slots": slots,
            "tasks": [{k: v for k, v in r.items() if k != "worktree"} for r in data.values()]}


def reconcile(root: Path, dry_run: bool = False, view: dict | None = None) -> dict:
    """`coven host reconcile`: close the In review backlog an autonomous host may close itself, through the Elder Witch's sign-off.

    Closed: tasks answered with no `changes` verdict, and submitted tasks whose branch `coven/<spec>-<task>` is already in the base here.
    The cloud takes the sign-off only when its operator allows it (COVEN_AUTONOMOUS_SIGNOFF); otherwise nothing changes and it says so."""
    view = view if view is not None else board.read(root)
    base = work.base_branch(root)
    items: list[tuple[str, str]] = []
    closed_no_change: list[str] = []  # closed on the board with no merge and not completed: reported only (FR-ST2, R6)
    for spec in view.get("specs") or []:
        for t in spec.get("tasks") or []:
            ref = f"{spec.get('spec')}#{t.get('task_id')}"
            if t.get("doer_state") == "done" and not t.get("merged") and t.get("status") != "completed":
                closed_no_change.append(ref)
            if t.get("doer_state") == "done" or t.get("status") == "completed" or t.get("merged"):
                continue
            if t.get("review_of"):
                continue  # a review job: the build it reviews reads its verdict, and a sign-off would replace it (the build waited)
            if t.get("doer_state") == "answered" and t.get("doer_verdict") != "changes":
                items.append((ref, "autonomous-signoff: reconciled, answered with no changes verdict"))
            elif t.get("doer_state") == "submitted":
                branch = work.branch_for({"spec": spec.get("spec"), "task_id": t.get("task_id")})
                if work._git(root, "branch", "--list", branch, check=False) and subprocess.run(
                        ["git", "merge-base", "--is-ancestor", branch, base], cwd=root, capture_output=True, check=False).returncode == 0:
                    items.append((ref, f"autonomous-signoff: reconciled, {branch} is in base {base}"))
    if dry_run or not items:
        return {"candidates": len(items), "reconciled": 0, "refused": 0, "tasks": [r for r, _ in items], "dry_run": dry_run,
                "closed_no_change": closed_no_change}
    sent = board.signoff(root, items)
    return {"candidates": len(items), "reconciled": sent["accepted"], "refused": len(sent["rejected"]), "tasks": [r for r, _ in items],
            "problems": sorted({p for r in sent["rejected"] for p in r["problems"]})[:3], "dry_run": False,
            "closed_no_change": closed_no_change}


def recheck(root: Path, ref: str, task: dict) -> dict:
    """A failed build whose worktree still holds the Dev's work: run the host's checks again, with no model run.

    For a failure the host caused (a missing dependency in the worktree, a file Kiro rewrote by itself), this
    submits the work that was already there. If the checks still fail, the task stays failed with the new reason."""
    record = load(root).get(ref) or {}
    path = Path(record.get("worktree") or worktree_dir(root, _slug(task)))
    if record.get("state") != "failed" or not path.exists() or record.get("kind") != "build":
        raise HostError(f"{ref} is not a failed build with its worktree on this host")
    link_dependencies(root, path)
    host = board.member(root)
    agent = record.get("agent") or agents.DEFAULT
    board.claim(root, task, agent=agent)  # take it back first: a 409 means another host has it now
    _update(root, ref, state="running", error=None)
    done, problem = submit_checked(root, task, agent, host, path, record.get("branch") or work.branch_for(task), not record.get("commits"))
    if done and done.get("action") == "submitted":
        done["reviews"] = ask_reviews(root, task, done["branch"], 1)
        return done
    if done:
        return done
    _update(root, ref, state="failed", error=(problem or "no change")[:300], finished_at=events.now_iso())
    _status(root, ref, "failed", agent, problem)
    return {"action": "failed", "task": ref, "agent": agent, "error": problem}


def reconcile_start(root: Path) -> dict:
    """At host start: make this host's records agree with the board (spec autonomous-tasks, R1.3 to R1.5).

    Drops the records of tasks the board closed, fails `running` records no live run backs, resends a state the board lacks,
    and keeps a board state newer than the record. It never sends `done` and never merges."""
    view = board.read(root) or {}
    seen: dict[str, dict] = {}
    for spec in view.get("specs") or []:
        for task in spec.get("tasks") or []:
            seen[f"{spec.get('spec')}#{task.get('task_id')}"] = task
    result = {"closed": 0, "resent": 0, "failed": 0, "undecided": []}
    me = config.host_id(root)
    for ref, record in load(root).items():
        task = seen.get(ref) or {}
        state, local = task.get("doer_state"), record.get("state")
        if (task.get("doer_host_id") and task["doer_host_id"] != me and int(task.get("takeovers") or 0) > 0
                and state in ("working", "submitted", "answered") and local in ("running", "failed", "needs_clarification", "needs_split", "held")):
            # Another host took it over while this one was away (autonomous-tasks R8.4, task 18): give way. Drop the record
            # and its worktree, keep the branch for a person, and send nothing for it.
            work._release_quietly(root, ref, "taken over by another host")
            remove_worktree(root, record.get("worktree"))
            _forget(root, ref)
            result["closed"] += 1
            continue
        gone = (not task and ref.startswith(f"{COUNCIL_SPEC}#") and any(sp.get("spec") == COUNCIL_SPEC for sp in view.get("specs") or []))
        if state in ("done", "merged", "replaced", "abandoned") or task.get("merged") or task.get("status") == "completed" or gone:
            # closed on the board, ticked in tasks.md, or a council task the board no longer has at all (it dropped off its
            # list): nobody could see or move it again, so its record goes; its branch is the cleanup's to judge
            work._release_quietly(root, ref, "closed on the board")  # else its claim is renewed forever and holds the task
            remove_worktree(root, record.get("worktree"))
            _drop_unused_branch(root, record)
            _forget(root, ref)
            result["closed"] += 1
            continue
        stamp = record.get("finished_at") or record.get("started_at") or ""
        if state and task.get("doer_ts") and str(task["doer_ts"]) > str(stamp):
            continue  # the board is newer: take its state, change nothing else
        agent = record.get("agent") or agents.DEFAULT
        if local == "running":
            reason = "host restarted"
            _update(root, ref, state="failed", error=reason, finished_at=events.now_iso())
            record = {**record, "state": "failed", "failure": record.get("failure") or {"cause": "error", "summary": reason}}
            _update(root, ref, failure=record["failure"])
            _status(root, ref, "failed", agent, reason, failure=record["failure"])
            result["failed"] += 1
        elif local in ("failed", "submitted", "answered") and state != local:
            _status(root, ref, local, agent, record.get("error"), branch=record.get("branch") if local == "submitted" else None,
                    failure=record.get("failure"))
            result["resent"] += 1
        elif local in ("needs_clarification", "needs_split", "held") and state != local:
            # the board has no word of it (it dropped off the list, or the status was lost): say it again, with the
            # witch's question or pieces, so the Chair and people see that it waits, and for what
            _send_outcome(root, ref, local, agent, question=record.get("question"), pieces=record.get("pieces"),
                          detail=(record.get("error") or None))
            result["resent"] += 1
        elif local not in ("failed", "submitted", "answered", "needs_clarification", "needs_split", "held"):
            result["undecided"].append(ref)
    return result


def failed_tasks(root: Path) -> dict[str, dict]:
    """ref -> task, for the failed builds this host still holds a worktree for."""
    tasks = specmap.load(root)
    out = {}
    for ref, record in load(root).items():
        task = record.get("plan_task") or tasks.get(ref)
        if record.get("state") == "failed" and record.get("kind") == "build" and task and record.get("worktree") and Path(record["worktree"]).exists():
            out[ref] = task
    return out


# A run that stopped and waits for a person: Retry lets the task be taken again. Not `running`, `submitted` or `answered`.
RETRYABLE = ("failed", "needs_clarification", "needs_split", "held")


def retry(root: Path, ref: str) -> dict:
    """Let the host take a stopped task again (failed, or one whose witch asked a question or asked to split it)."""
    record = load(root).get(ref)
    if not record or record.get("state") not in RETRYABLE:
        raise HostError(f"{ref} is not a failed or waiting task of this host")
    remove_worktree(root, record.get("worktree"))
    _drop_unused_branch(root, record)
    _forget(root, ref)
    try:
        board.task_status(root, ref, "queued", agent=record.get("agent"), detail="queued again on its host")
    except Exception as exc:  # noqa: BLE001 - the board catches up when the task runs
        _swallowed("retry", exc, ref)
    return {"action": "retry", "task": ref}
