"""Reviews and verdicts: asking White Hat, Black Hat and the Elder Witch for a build, reading what they answer, the Chair's decision, and
the merge a qualified branch gets. Also a council job (a review or a plan task) as a witch runs it."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable

from .. import agents, board, config, taskkey, work
from .common import CHAIR, COUNCIL_SPEC, MAX_REVIEW_ROUNDS, REVIEWERS, RUN_TIMEOUT, Runner, VERDICT, _forget, _note, _slug, _swallowed, _update, load, short_text
from .git_ops import check_failures, drop_branch, merge_check, merge_into_base, remove_worktree
from .prompts import chair_prompt, review_diff
from .runner import _env, forget_sessions


def review_job_id(task: dict, suffix: str, round_: int, project: str) -> str:
    """The id of one reviewer's job for one review round of a task (unique across specs and rounds)."""
    if task.get("spec") == COUNCIL_SPEC and round_ == 1:
        return f"{task['task_id']}-{suffix}"[:20]
    return f"v{taskkey.for_task(project, task)[:9]}{suffix}{round_}"


def ask_reviews(root: Path, task: dict, branch: str, round_: int = 1) -> list[str]:
    """A build was submitted: White Hat tests it, Black Hat attacks it, the Elder Witch checks its design, each on its branch.

    Each answers with a verdict. With auto-merge on, the host acts on the verdicts (`settle_reviews`); without it, people read them."""
    ref = f"{task['spec']}#{task['task_id']}"
    project = config.project_id(root)
    made = []
    tip = work._git(root, "rev-parse", branch, check=False).strip()  # the tip these reviews cover
    tips: dict[str, str] = {}
    record = load(root).get(ref) or {}
    pending = record.get("review_jobs") or []
    if pending and tip and record.get("review_round") == round_ and all((record.get("review_tips") or {}).get(j) == tip for j in pending):
        return pending  # these reviews of this tip are already queued: no second set
    for agent, suffix, verb in REVIEWERS:
        job_id = review_job_id(task, suffix, round_, project)
        try:
            board.task_create(root, COUNCIL_SPEC, job_id, f"{verb} {ref}{f' (round {round_})' if round_ > 1 else ''}: {task.get('title') or ''}"[:100], agent,
                              f"Review branch {branch} for {ref}. Its verify command: {task.get('verify') or 'none'}. Declared paths: "
                              f"{', '.join(task.get('paths') or [])}. Run the pre-check (paths, verify, acceptance) first, then compare the diff against the base and "
                              "report what passes and what breaks, each finding with its severity (P0, P1, P2).",
                              source=task.get("source"), branch=branch, review_of=ref,
                              key=taskkey.task_key(project, "job", ref, f"{suffix}{round_}"), sender=agents.DEFAULT, expects="review")
            made.append(f"{COUNCIL_SPEC}#{job_id}")
            if tip:
                tips[f"{COUNCIL_SPEC}#{job_id}"] = tip
        except Exception as exc:  # noqa: BLE001 - a review job is a courtesy; people can still ask for one
            _swallowed("ask_reviews", exc, ref)
    _update(root, ref, review_round=round_, review_jobs=made, review_tips=tips, review_hold=None)
    return made


def verdict_of(text: str | None) -> tuple[str | None, str]:
    """('pass' | 'changes' | None, the reason) from a reviewer's answer: the last `VERDICT:` line counts."""
    found = list(VERDICT.finditer(text or ""))
    if not found:
        return None, ""
    last = found[-1]
    return last.group(1).lower(), " ".join(last.group(2).split())[:300]


# ------------------------------------------------------------ auto-merge (opt-in)
#
# A submitted build is reviewed by White Hat, Black Hat and the Elder Witch. With `--auto-merge` the host that holds the
# branch acts on their verdicts: changes go back to the Dev (at most two reworks), three passes go to the Chair (Senior
# Kiro), and when she decides to merge the host checks it is qualified (no person rejected it, it merges cleanly, the
# project check passes on the merged tree) and only then pushes the base branch. Any doubt holds it for a person.


def renumbered(record: dict, task: dict | None) -> str | None:
    """A spec task is known by its number in tasks.md; when the file is renumbered, that number is another task. The title
    the host recorded when it took the task, against the title now at that number: the reason to stop, or None."""
    then, now = str(record.get("title") or "").strip(), str((task or {}).get("title") or "").strip()
    if not then or not now or then == now or record.get("plan_task"):
        return None
    return f"tasks.md changed: {record.get('task') or 'this task'} is now \"{short_text(now, 80)}\"; its branch was built for \"{short_text(then, 80)}\""


def widen(task: dict, view: dict) -> dict:
    """`task` with the paths people allowed for it on the board (`extra_paths`, POST /v1/board/paths) added to the declared
    ones: the path check after the run and the guard during it both use them. tasks.md is not touched."""
    ref = f"{task.get('spec')}#{task.get('task_id')}"
    extra = next((t.get("extra_paths") or [] for sp in view.get("specs") or [] if sp.get("spec") == task.get("spec")
                  for t in sp.get("tasks") or [] if f"{sp.get('spec')}#{t.get('task_id')}" == ref), [])
    if not extra:
        return task
    return {**task, "paths": list(dict.fromkeys([*(task.get("paths") or []), *extra]))}


def live_refs(view: dict) -> set[str]:
    """Refs some host is running now, by the board's run monitor (a run whose host went silent for 12 minutes is not live)."""
    return {r.get("ref") for r in (view.get("monitor") or {}).get("runs") or [] if r.get("heartbeat") != "DISCONNECTED" and r.get("ref")}


def plan_waits_for(view: dict, ref: str) -> str | None:
    """An approved plan's tasks run in order: the first earlier task of the same plan not yet done, or None.

    The Elder Witch writes them as steps (the second builds on the first), so the next one is built only from a
    base that already holds the earlier ones, and none is merged before the ones it builds on."""
    spec, _, task_id = ref.partition("#")
    tasks = next((s.get("tasks") or [] for s in view.get("specs") or [] if s.get("spec") == spec), [])
    me = next((t for t in tasks if str(t.get("task_id")) == task_id), None)
    if not me or not me.get("from_plan"):
        return None
    for t in tasks[: tasks.index(me)]:
        finished = t.get("status") == "completed" or t.get("merged") or t.get("doer_state") in ("done", "replaced")
        if t.get("from_plan") == me["from_plan"] and not finished:
            return f"{spec}#{t.get('task_id')}"
    return None


def review_state(view: dict, jobs: list[str]) -> dict[str, dict]:
    """job ref -> {state, verdict, agent, detail} as the board knows them now."""
    tasks = {f"{s.get('spec')}#{t.get('task_id')}": t for s in view.get("specs") or [] for t in s.get("tasks") or []}
    def verdict(t: dict) -> str | None:
        # The board's field, else the status line the host wrote ("verdict: pass — …"), which an older cloud keeps too.
        if t.get("doer_verdict") in ("pass", "changes"):
            return t["doer_verdict"]
        found = re.match(r"verdict:\s*(pass|changes)\b", str(t.get("doer_detail") or ""), re.I)
        return found.group(1).lower() if found else None
    def state(t: dict) -> str | None:
        # closed by a sign-off or by hand: finished, like answered (with its verdict, if one is left; none is a hold, not a wait)
        return "answered" if t.get("doer_state") == "done" or t.get("status") == "completed" else t.get("doer_state")
    return {j: {"state": state(tasks.get(j) or {}), "verdict": verdict(tasks.get(j) or {}),
                "agent": (tasks.get(j) or {}).get("agent"), "detail": (tasks.get(j) or {}).get("doer_detail")} for j in jobs}


def stale_reviews(root: Path, record: dict, jobs: list[str]) -> list[str]:
    """Review jobs whose pass covers a tip other than the branch's current one (or a tip nobody recorded): those passes do not count."""
    tip = work._git(root, "rev-parse", record.get("branch") or "", check=False).strip() if record.get("branch") else ""
    tips = record.get("review_tips") or {}
    return [j for j in jobs if not tip or tips.get(j) != tip]


DECISION = re.compile(r"^\s*DECISION:\s*(merge|hold)\b[\s:—–-]*(.*)$", re.I | re.M)


def _hold(root: Path, ref: str, record: dict, why: str) -> dict:
    """Stop the automation on this task until a person acts (or it is reworked): say why once."""
    if record.get("review_hold") != why:
        _update(root, ref, review_hold=why)
        _note(root, f"Auto-merge holds {ref} for a person: {why}"[:400], record.get("agent") or agents.DEFAULT, ref, kind="question", host_says=True)
    return {"action": "held", "task": ref, "why": why}


REVIEW_UNFINISHED = "a review could not finish"


NO_VERDICT = "a reviewer gave no verdict"


REVIEW_FAIL_WAIT = 3600  # seconds a failed review may take to run again (the Chair requeues a cut-off run) before the hold


def settle_reviews(root: Path, ref: str, record: dict, view: dict, chat: dict, notes: list[dict], runner: Runner,
                   rework: Callable[[str, list[dict]], None], reask: Callable[[int], list[str]] | None = None) -> dict | None:
    """One look at a submitted build's reviews. Returns what was done, or None while the reviewers still work."""
    if str(record.get("review_hold") or "").startswith((REVIEW_UNFINISHED, NO_VERDICT)):
        jobs = record.get("review_jobs") or []
        if jobs and all(r["state"] == "answered" and r["verdict"] for r in review_state(view, jobs).values()):
            # the reviews ran again (the Chair's requeue or a person's Retry) and each has a verdict now: the hold is over
            record = _update(root, ref, review_hold=None, review_failed_at=None)
    held = str(record.get("review_hold") or "")
    if any(m in held for m in MERGE_BROKE):
        # held before the Chair could send it back (an older host, or a person's Accept): she does it now
        sent = merge_rework(root, ref, record, held, [], rework)
        if sent:
            return sent
    if record.get("review_hold"):
        return None
    if plan_waits_for(view, ref):
        return None  # an earlier step of its plan is not merged yet: this one waits, reviewed or not
    jobs = record.get("review_jobs") or []
    if not jobs:
        return None
    reviews = review_state(view, jobs)
    if any(r["state"] not in ("answered", "failed") for r in reviews.values()):
        return None
    vetoes = [f for f in work.feedback(root, record, chat, notes) if f.get("role") == "human" and f.get("kind") in ("reject", "suggestion", "idea")]
    if vetoes:
        return _hold(root, ref, record, f"a person said {vetoes[-1].get('kind')}: {short_text(vetoes[-1].get('message'))}")
    failed = [j for j, r in reviews.items() if r["state"] == "failed"]
    if failed:
        # A run cut off (Kiro down, a usage limit, a restart) is queued again by the Chair: wait for it a while, then hold.
        first = record.get("review_failed_at")
        if not first:
            first = time.time()
            record = _update(root, ref, review_failed_at=first)
        if time.time() - float(first) < REVIEW_FAIL_WAIT:
            return None
        return _hold(root, ref, record, f"{REVIEW_UNFINISHED} ({', '.join(failed)})")
    if record.get("review_failed_at"):
        record = _update(root, ref, review_failed_at=None)
    silent = [j for j, r in reviews.items() if r["verdict"] is None]
    if silent:
        return _hold(root, ref, record, f"{NO_VERDICT} ({', '.join(silent)})")  # never guess one
    changes = [r for r in reviews.values() if r["verdict"] == "changes"]
    if changes:
        if (record.get("review_round") or 1) >= MAX_REVIEW_ROUNDS:
            return _hold(root, ref, record, f"still not passed after {MAX_REVIEW_ROUNDS - 1} reworks")
        said = [{"from": agents.label(r.get("agent") or ""), "role": "member", "kind": "review", "message": r.get("detail") or "no verdict given"} for r in changes]
        rework(ref, said)
        return {"action": "rework", "task": ref, "round": (record.get("review_round") or 1) + 1}
    stale = stale_reviews(root, record, list(reviews))
    if stale:
        # The branch moved (or the reviews recorded no tip): their passes are void. Ask for a new round on the current tip.
        round_ = (record.get("review_round") or 1) + 1
        if reask is None or round_ > MAX_REVIEW_ROUNDS:
            return _hold(root, ref, record, f"the branch changed after its reviews passed ({', '.join(stale)}); they must run again")
        reask(round_)
        return {"action": "re-review", "task": ref, "round": round_}
    # Every reviewer passed: the senior decides.
    if CHAIR not in agents.installed(root):
        return _hold(root, ref, record, f"every reviewer passed, but no {agents.label(CHAIR)} runs on this host to decide the merge")
    files = sorted(f for f in work._git(root, "diff", "--name-only", f"{record['base']}...{record['branch']}", check=False).splitlines() if f)
    host = board.member(root)
    text, error = runner(root, CHAIR, chair_prompt(ref, record, files, reviews, review_diff(root, record["branch"])), _env(root, host, CHAIR, ref), RUN_TIMEOUT)
    found = list(DECISION.finditer(text or ""))
    decision, why = (found[-1].group(1).lower(), " ".join(found[-1].group(2).split())[:200]) if found else (None, "")
    if decision != "merge":
        return _hold(root, ref, record, f"the Chair holds it: {why or error or 'no decision given'}")
    return merge_qualified(root, ref, record, [r.get("agent") or "" for r in reviews.values()], rework=rework)


MAX_MERGE_REWORKS = 2  # times the Chair sends a branch that broke the merge back to the Dev; then a person decides
MERGE_BROKE = ("does not merge cleanly into", "failed on the merged tree")  # the hold reasons a rework can fix


def merge_rework(root: Path, ref: str, record: dict, why: str, failures: list[str], rework: Callable[[str, list[dict]], None] | None) -> dict | None:
    """The merge failed for a reason in the branch (a conflict, the project check failed on the merged tree): the Chair sends
    it back to the Dev with what failed, at most MAX_MERGE_REWORKS times. The rework merges the base into the branch first
    (a conflict is hers to resolve), then the reviews and the Chair's decision run again. None: not this time (a person)."""
    tried = int(record.get("merge_reworks") or 0)
    if rework is None or tried >= MAX_MERGE_REWORKS:
        return None
    named = re.search(r"see (merge-check-[\w.-]+\.log)", why)
    if not failures and named:
        failures = check_failures(config.coven_dir(root) / "data" / named.group(1))
    failing = ("; failing: " + " | ".join(failures)) if failures else ""
    message = (f"The merge into {record.get('base') or 'the base'} failed: {why}{failing}. Merge the base into your branch, "
               "fix what breaks (keep your change), and run the project check before you finish.")[:1200]
    _update(root, ref, merge_reworks=tried + 1, review_hold=None, review_failed_at=None)
    _note(root, f"{agents.label(CHAIR)} sends {ref} back to the Dev ({tried + 1} of {MAX_MERGE_REWORKS}): {why}{failing}"[:400],
          CHAIR, ref, kind="review", host_says=True)
    rework(ref, [{"from": agents.label(CHAIR), "role": "member", "kind": "review", "message": message}])
    return {"action": "rework", "task": ref, "why": f"the merge failed ({why}); the Dev reworks it ({tried + 1} of {MAX_MERGE_REWORKS})"}


def merge_qualified(root: Path, ref: str, record: dict, reviewers: list[str], decided_by: str = CHAIR, author: str | None = None,
                    rework: Callable[[str, list[dict]], None] | None = None) -> dict:
    """Merge the branch into the base in a throw-away checkout, run the project check there, push the base. Never force.

    Decided by the Chair (auto-merge) or by a person's Accept (`decided_by` "person", `author`): the checks are the same."""
    who = f"{author or 'a person'}'s Accept" if decided_by == "person" else f"{agents.label(CHAIR)}'s decision"
    passed = f"reviewed and passed by {', '.join(agents.label(r) for r in reviewers)}" if reviewers else "accepted by a person"
    branch, base = record["branch"], record["base"]
    done = merge_into_base(root, branch, base, f"merge-{_slug({'spec': ref.split('#')[0], 'task_id': ref.split('#')[1]})}",
                           f"Merge {branch} ({ref}): {passed}; merged by {who}", f"merge-check-{ref.replace('#', '-')}.log")
    if not done["ok"]:
        if done.get("kind") in ("conflict", "check_failed"):
            sent = merge_rework(root, ref, record, done["why"], done.get("failures") or [], rework)
            if sent:
                return sent
        return _hold(root, ref, record, done["why"])
    sha, remote, local = done["commit"], done["pushed"], done["local"]
    # Clean up: the task's worktree and branch, here and on origin.
    remove_worktree(root, record.get("worktree"))
    drop_branch(root, branch, remote)
    try:
        board.task_merged(root, ref, branch, sha, base, reviewers, "person" if decided_by == "person" else CHAIR, author if decided_by == "person" else None)
    except Exception as exc:  # noqa: BLE001
        _swallowed("merge_qualified", exc, ref)
    passers = f"{', '.join(agents.label(r) for r in reviewers)} passed it, " if reviewers else ""
    _note(root, f"Merged {ref} into {base} at {sha[:7]}{' and pushed' if remote else ''}: {passers}merged on {who}, "
                f"`{merge_check(root)}` passed on the merged tree. Working copy {local}."[:400],
          CHAIR, ref, kind="note", host_says=True)
    work._release_quietly(root, ref, "merged")
    _forget(root, ref)
    forget_sessions(root, ref)
    return {"action": "merged", "task": ref, "commit": sha, "base": base, "pushed": remote}
