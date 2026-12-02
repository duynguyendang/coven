"""Classify a stuck task from explicit evidence (standard library only).

Every evidence field is tri-state: True, False, or None (not checked / not
known). Only an explicit value counts. Missing evidence never cancels or
reworks a task; it gives "unknown".
"""
from __future__ import annotations

NEEDS_WORK = "needs-work"
DONE_MERGED = "done-merged"
SUPERSEDED = "superseded"
OBSOLETE = "obsolete"
UNKNOWN = "unknown"
CLASSES = (NEEDS_WORK, DONE_MERGED, SUPERSEDED, OBSOLETE, UNKNOWN)


def classify_stuck(
    state: str | None = None,
    branch_known_locally: bool | None = None,
    tip_in_base: bool | None = None,
    later_merged_task_same_paths: bool | None = None,
    task_still_in_tasks_md: bool | None = None,
) -> str:
    """Return one of CLASSES. `state` is informational: a host being offline
    or a state alone is never evidence to cancel."""
    if tip_in_base is True:
        return DONE_MERGED
    if later_merged_task_same_paths is True:
        return SUPERSEDED
    if task_still_in_tasks_md is False:
        return OBSOLETE
    if branch_known_locally is not True:
        return UNKNOWN
    if (tip_in_base is False and later_merged_task_same_paths is False
            and task_still_in_tasks_md is True):
        return NEEDS_WORK
    return UNKNOWN


# ------------------------------------------------------------------ the read-only audit (`coven audit-stuck`)
# It reads the board, tasks.md and git (here and the remote-tracking refs of origin) and prints a class with its
# evidence. It makes no cancel call and no board write: a person or the Chair decides what to do with the output.

import subprocess
from pathlib import Path

DONE_STATES = ("done", "replaced")


def _git(root: Path, *args: str) -> str | None:
    """stdout of a read-only git command, or None when it fails or times out."""
    try:
        done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def is_stuck(task: dict) -> bool:
    """A leaf task someone started (a doer state, a claim or an orphan mark) that is not finished."""
    if task.get("leaf") is False or task.get("merged") or task.get("doer_state") in DONE_STATES:
        return False
    if task.get("status") == "completed":
        return False
    return bool(task.get("doer_state") or task.get("claimed_by") or task.get("orphaned"))


def _paths(task: dict, local: dict | None) -> list[str]:
    value = (local or {}).get("paths") or task.get("paths") or []
    return [p for p in value if isinstance(p, str)]


def audit_task(root: Path, spec: str, task: dict, board_specs: list[dict], local_tasks: dict, base: str, me: str | None) -> dict:
    from . import specmap
    from .work import branch_for

    ref = f"{spec}#{task['task_id']}"
    branch = branch_for({"spec": spec, "task_id": task["task_id"]})
    local_ref = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    origin_ref = _git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}")
    tip = local_ref or origin_ref
    row: dict = {"task": ref, "state": task.get("doer_state") or ("claimed" if task.get("claimed_by") else None),
                 "branch": branch, "local": bool(local_ref), "origin": bool(origin_ref), "commit": tip}
    in_base = None
    row["merge"] = None
    if tip and base:
        if _git(root, "merge-base", "--is-ancestor", tip, base) is None:
            in_base = False
        else:
            # A branch that never got a commit of its own is an ancestor of the base too. Only a merge commit that
            # names the branch is evidence of a merge; an ancestor alone stays unknown (None), never "merged".
            merge = _git(root, "log", base, "--merges", "-F", f"--grep=Merge {branch} ", "--format=%H", "-1")
            if merge:
                in_base, row["merge"] = True, merge
    # a spec with a tasks.md here can say a task is gone; a board-only spec (chat tasks) cannot
    has_file = any(t.get("spec") == spec for t in local_tasks.values())
    in_md = (ref in local_tasks) if has_file else None
    mine = _paths(task, local_tasks.get(ref))
    later = None
    why = None
    if mine and tip:
        later = False
        tip_time = _git(root, "log", "-1", "--format=%ct", tip)
        for s in board_specs:
            for o in s.get("tasks") or []:
                oref = f"{s.get('spec')}#{o.get('task_id')}"
                merged = o.get("merged")
                if oref == ref or not merged or not merged.get("commit"):
                    continue
                theirs = _paths(o, local_tasks.get(oref))
                # superseded only when the merged task declares every path of this one, its commit is in the
                # base here, and it is newer than this branch's tip; any doubt leaves `later` unknown
                if not theirs or not all(specmap.covers({"paths": theirs}, p) for p in mine):
                    continue
                when = _git(root, "log", "-1", "--format=%ct", merged["commit"])
                if when is None or tip_time is None or _git(root, "merge-base", "--is-ancestor", merged["commit"], base) is None:
                    later = None if later is False else later
                    continue
                if int(when) >= int(tip_time):
                    later, why = True, {"task": oref, "commit": merged.get("commit")}
                    break
            if later:
                break
    row["later_merged"] = why
    cls = classify_stuck(row["state"], bool(tip), in_base, later, in_md)
    other = task.get("branch_host")
    if not tip and other and other != me:  # the commits live on another host: this one cannot see them
        cls = UNKNOWN
        row["next"] = f"run `coven audit-stuck` on host {other}: the branch {branch} is only there"
    elif cls == UNKNOWN:
        row["next"] = "not enough evidence: check the branch and tasks.md by hand; do not cancel"
    row["class"] = cls
    return row


def audit(root: Path, view: dict, me: str | None = None) -> list[dict]:
    from . import specmap
    from .work import WorkError, base_branch

    try:
        base = base_branch(root)
    except WorkError:
        base = ""
    local_tasks = specmap.load(root)
    specs = view.get("specs") or []
    rows = []
    for s in specs:
        for t in s.get("tasks") or []:
            if is_stuck(t):
                rows.append(audit_task(root, str(s.get("spec")), t, specs, local_tasks, base, me))
    return rows


def render(rows: list[dict]) -> str:
    if not rows:
        return "no stuck tasks"
    out = []
    for r in rows:
        where = ", ".join(n for n, on in (("here", r["local"]), ("origin", r["origin"])) if on) or "not here or on origin"
        line = f"{r['task']}  {r['class']}  state={r['state'] or '-'}  branch={r['branch']} ({where})  commit={(r['commit'] or '-')[:12]}"
        if r.get("later_merged"):
            line += f"  later merged: {r['later_merged']['task']} @ {str(r['later_merged'].get('commit') or '-')[:12]}"
        out.append(line)
        if r.get("next"):
            out.append(f"    -> {r['next']}")
    return "\n".join(out)
