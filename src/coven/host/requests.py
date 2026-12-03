"""Chat requests and the Chair's triage: which request a host answers, running it, a plan the council makes, and pausing when Kiro is down."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .. import agents, board, chair, config, consult, council, sessions, taskkey, work
from .build import failure_facts
from .common import CHAIR, COUNCIL_SPEC, HostError, MAX_JOBS, MAX_PLAN_TASKS, PLANNER, RUN_TIMEOUT, Runner, _note, _status, _swallowed
from .git_ops import carry_changes, prepare_worktree, remove_worktree
from .prompts import BRAINSTORM, CHALLENGER, REQUEST_MAX_AGE_HOURS, REQUEST_SPEC, SCRIBE, brainstorm_prompt, challenge_prompt, job_prompt, plan_prompt, request_prompt, request_ref, review_diff, steps_of, triage_prompt
from .reviews import verdict_of
from .runner import _env, ask_witch, consulting, forget_sessions, run_agent, session_for
from .scribe import _clean_path, prepare, prepare_steps


def is_triage(message: dict) -> bool:
    """A `do` that names no witch (or the Chair) is for the Chair to understand and dispatch."""
    return not message.get("to") or agents.resolve(message.get("to")) == CHAIR


def request_agent(message: dict) -> str | None:
    """The witch a `do` request is addressed to: the one named, else the Chair. Never the Dev (she builds from tasks)."""
    if is_triage(message):
        return CHAIR
    agent = agents.resolve(message.get("to"))
    return agent if agent and agents.kind(agent) != "build" else None


def for_chair(message: dict) -> bool:
    """A message the Chair handles: a `do` with no witch, or an ask, idea or suggestion to the council as a whole."""
    if message.get("kind") == "do":
        return is_triage(message)
    return message.get("kind") in ("ask", "idea", "suggestion") and is_triage(message)


def open_requests(chat: dict, now=None) -> list[dict]:
    """Messages a host takes, oldest first: `do` requests, and what is said to the council as a whole (the Chair). Last day only."""
    from datetime import datetime, timedelta, timezone

    now = now or datetime.now(timezone.utc)
    closed = {m.get("reply_to") for m in chat.get("messages") or [] if m.get("role") == "council" and m.get("kind") in ("answer", "error")}
    out = []
    for m in chat.get("messages") or []:
        if m.get("role") != "human" or not m.get("message_id") or m["message_id"] in closed:
            continue
        if not (m.get("kind") == "do" and request_agent(m)) and not for_chair(m):
            continue
        at = council._parse_ts(m.get("ts"))
        if at is None or now - at > timedelta(hours=REQUEST_MAX_AGE_HOURS):
            continue
        out.append(m)
    return out


# what prepare() raises when her answer holds no proposal: the job was about something else
NOTHING_USABLE = ("the Scribe proposed nothing usable", "the Scribe did not reply with proposals")


def _scribe_answers(root: Path, reply: str | None, ref: str, agent: str, guidance: str | None, only: str | None, runner: Runner,
                    job: str | None = None, autonomous: bool = False, fallback: bool = False) -> dict | None:
    """A request or a job for the Scribe: prepare the tasks, answer with the proposal. With `fallback`, None when she proposed
    nothing usable: the job was not about annotations, and the caller runs it as an ordinary job instead of failing it."""
    handed_back = False  # on the fallback the caller still runs the job: its claim stays
    try:
        result = prepare(root, runner, guidance=guidance, only=only, autonomous=autonomous)
        steps = prepare_steps(result)
        if reply:
            for step in steps:
                board.answer(root, reply, step, role=agent, kind="answer")
        if job:
            _status(root, job, "answered", agent, steps[0])
        return {"action": "answered", "task": ref, "agent": agent, "prepared": result}
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:300] if isinstance(exc, (HostError, work.WorkError)) else f"{type(exc).__name__}: {exc}"[:300]
        if fallback and isinstance(exc, HostError) and reason in NOTHING_USABLE:
            handed_back = True
            return None
        if reply:
            try:
                board.answer(root, reply, f"{agents.label(agent)} could not do it: {council.plain_error(reason)}"[:400], role=agent, kind="error")
            except Exception as exc:  # noqa: BLE001
                _swallowed("_scribe_answers", exc, ref)
        if job:
            _status(root, job, "failed", agent, reason)
        return {"action": "failed", "task": ref, "agent": agent, "error": reason}
    finally:
        if not handed_back:
            work._release_quietly(root, job or ref, "answered")


def _chat_run(root: Path, ref: str, agent: str, state: str, code: str | None = None, note: str | None = None) -> None:
    """Best effort: a cloud error never blocks the answer."""
    try:
        board.chat_run(root, ref, agent, state, code, note)
    except Exception as exc:  # noqa: BLE001
        _swallowed("_chat_run", exc, ref)


def _chat_failure_code(error) -> str:
    text = str(error or "").lower()
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "no answer" in text:
        return "no_answer"
    if "kiro" in text:
        return "kiro_error"
    return "error"


def execute_request(root: Path, message: dict, agent: str, runner: Runner = run_agent, notes: list[dict] | None = None,
                    context: dict | None = None, autonomous: bool = False) -> dict:
    """Run the witch on one chat request and answer it in the chat. Never raises."""
    result = {"action": "failed"}
    ref = request_ref(message)
    _chat_run(root, ref, agent, "working")
    try:
        result = _execute_request(root, message, agent, runner, notes, context, autonomous)
        return result
    finally:
        if result.get("action") == "answered":
            _chat_run(root, ref, agent, "answered")
        elif result.get("action") != "paused":
            _chat_run(root, ref, agent, "failed", _chat_failure_code(result.get("error")), result.get("error"))
        # One answer per message. The reply goes through the relay and may reach the cloud after this host's next
        # look at the chat; without this the message still looks open and is taken again (one error per tick).
        # A message paused because Kiro is down is kept: it is answered when Kiro is back.
        if result.get("action") != "paused":
            council._remember(root, message["message_id"])
            _PAUSE_SAID.discard(message["message_id"])


_PAUSE_SAID: set[str] = set()  # messages told "paused" by this host (once each)


def _paused(root: Path, reply: str, role: str, ref: str, agent: str, reason: str) -> dict:
    """Kiro's models are down: say so once on the message, keep it open, answer later."""
    if reply not in _PAUSE_SAID:
        _PAUSE_SAID.add(reply)
        try:
            board.answer(root, reply, council.KIRO_PAUSED, role=role, kind="working")
        except Exception as exc:  # noqa: BLE001
            _swallowed("_paused", exc, ref)
    return {"action": "paused", "task": ref, "agent": agent, "error": reason}


def _execute_request(root: Path, message: dict, agent: str, runner: Runner, notes: list[dict] | None, context: dict | None,
                     autonomous: bool = False) -> dict:
    ref = request_ref(message)
    host = board.member(root)
    reply = message["message_id"]
    if is_triage(message):
        return execute_triage(root, message, host, runner, notes, context)
    if reply not in _PAUSE_SAID:
        try:
            board.answer(root, reply, f"{agents.info(agent)['label']} is on it, on {host}.", role=agent, kind="working")
        except Exception as exc:  # noqa: BLE001 - the status line is a courtesy
            _swallowed("_execute_request", exc, ref)
    _status(root, ref, "working", agent)
    if agent == SCRIBE:
        return _scribe_answers(root, reply, ref, agent, message.get("message"), message.get("task"), runner, job=ref, autonomous=autonomous)
    path = None
    try:
        prompt = request_prompt(message, agent, host, root, notes)
        if agents.kind(agent) == "inspect":
            base = work.base_branch(root)
            path, _ = prepare_worktree(root, {"spec": REQUEST_SPEC, "task_id": reply[-12:]}, base, detached=True, suffix=f"--{agent}")
            carry_changes(root, path)
            cwd = path
        else:
            cwd = root
        text, error = runner(cwd, agent, prompt, _env(root, host, agent, ref), RUN_TIMEOUT)
        steps = steps_of(council.SELF_NAME.sub("", text or "", count=1)) if text else []
        if not steps:
            raise HostError(error or "the run gave no answer")
        for step in steps:
            board.answer(root, reply, step, role=agent, kind="answer")
        _status(root, ref, "answered", agent, steps[0])
        return {"action": "answered", "task": ref, "agent": agent, "steps": len(steps)}
    except Exception as exc:  # noqa: BLE001 - a crashed run must not take the host down
        reason = str(exc)[:300] if isinstance(exc, (HostError, work.WorkError)) else f"{type(exc).__name__}: {exc}"[:300]
        if council.kiro_down(reason):
            return _paused(root, reply, agent, ref, agent, reason)
        try:
            board.answer(root, reply, f"{agents.info(agent)['label']} could not do it: {council.plain_error(reason)}"[:400], role=agent, kind="error")
        except Exception as exc:  # noqa: BLE001
            _swallowed("_execute_request", exc, ref)
        _status(root, ref, "failed", agent, reason, failure=failure_facts(root, ref, agent, reason))
        return {"action": "failed", "task": ref, "agent": agent, "error": reason}
    finally:
        if path:
            remove_worktree(root, path)
        work._release_quietly(root, ref, "answered")


def parse_triage(text: str) -> tuple[str, list[dict]]:
    """(summary, jobs) from the Chair's reply. Jobs that name no usable witch are dropped. Raises HostError if there is no JSON."""
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HostError("the Chair did not reply with a plan")
    jobs = []
    for item in data.get("jobs") or []:
        if not isinstance(item, dict):
            continue
        agent = agents.resolve(item.get("agent"))
        title = " ".join(str(item.get("title") or "").split())
        question = item.get("expects") == "answer" or item.get("question") is True
        if not agent or agent in (CHAIR,) or not title or (agents.kind(agent) == "build" and not question):
            continue  # the Dev may only be asked a question about the code; she builds from approved tasks
        jobs.append({"agent": agent, "title": title[:100], "detail": " ".join(str(item.get("detail") or "").split())[:330],
                     "plan": item.get("plan") is True and agent == PLANNER, "expects": "answer" if agents.kind(agent) == "build" else None})
    return " ".join(str(data.get("answer") or data.get("summary") or "").split()), jobs[:MAX_JOBS]


def design_check(root: Path, message: dict, ref: str, runner: Runner, host: str, context: dict | None) -> dict:
    """A message about design: the Chair asks the Elder Witch first, and answers with her words (spec witch-collaboration, R3)."""
    question = str(message.get("message") or "")
    if (agents.owner_of(question)[:1] != [PLANNER] or message.get("kind") not in ("ask", "idea", "suggestion")
            or consult.used(root, ref) >= consult.MAX_PER_TASK):
        return {}
    if PLANNER not in agents.installed(root):
        online = PLANNER in set((context or {}).get("online") or [])
        return {"design": None, "design_waits": not online}
    consult.count(root, ref)
    answer = ask_witch(root, ref, CHAIR, PLANNER, question, runner, 1, host)
    if answer.startswith("unavailable"):
        return {"design": None, "design_waits": True}
    _note(root, f"{agents.label(PLANNER)} on the design question: {answer}"[:400], PLANNER, ref, kind="answer", host_says=True)
    return {"design": answer}


def execute_triage(root: Path, message: dict, host: str, runner: Runner, notes: list[dict] | None = None,
                   context: dict | None = None) -> dict:
    """The Chair reads a request, makes a task for each witch it needs, and says so in the chat."""
    reply, ref = message["message_id"], request_ref(message)
    try:
        if message.get("kind") == "do" and reply not in _PAUSE_SAID:
            board.answer(root, reply, f"{agents.label(CHAIR)} is on it, on {host}.", role=CHAIR, kind="working")
        _status(root, ref, "working", CHAIR)
        context = {**(context or {}), **design_check(root, message, ref, runner, host, context)}
        prompt = triage_prompt(message, host, root, notes, context)
        env = _env(root, host, CHAIR, ref)
        thread = None
        try:  # the chat's current thread; a New chat starts another, and the Chair's sessions of older threads go
            thread = council.thread_ref(board.chat(root))
            for old in {k.split("|")[0] for k in sessions._sessions(root) if k.startswith(sessions.THREAD_PREFIX)} - {thread}:
                forget_sessions(root, old)
        except Exception as exc:  # noqa: BLE001
            _swallowed("execute_triage", exc, ref)
        if thread:  # the Chair resumes this chat's session; a New chat starts another thread and the old one is forgotten
            env["COVEN_SESSION"] = thread
            sid = session_for(root, thread, CHAIR)
            if sid:
                env["COVEN_RESUME_ID"] = sid
        text, error = runner(root, CHAIR, prompt, env, RUN_TIMEOUT)
        if not text and error and "did not finish" in error:
            text, error = runner(root, CHAIR, prompt, env, RUN_TIMEOUT)  # a cut-off run: once more
        summary, jobs = parse_triage(council.SELF_NAME.sub("", text or "", count=1)) if text else ("", [])
        if not text:
            raise HostError(error or "the run gave no answer")
        made = []
        for number, job in enumerate(jobs, start=1):
            task_id = f"r{reply[-10:]}-{number}"  # 10 hex: 6 (16 million) gave a 3% chance of two requests colliding in 1,000
            board.task_create(root, COUNCIL_SPEC, task_id, job["title"], job["agent"], job["detail"], source=reply, plan=job.get("plan", False),
                              key=taskkey.task_key(config.project_id(root), "job", reply, number - 1), sender=CHAIR,
                              expects=job.get("expects") or ("plan" if job.get("plan") else "answer"), reply_to=reply)
            made.append(f"{COUNCIL_SPEC}#{task_id}")
        lines = [summary or "Understood."]
        online = set((context or {}).get("online") or [])
        lines += [f"{n}. {agents.label(j['agent'])}: {'plan: ' if j.get('plan') else ''}{j['title']}"
                  + ("" if not online or j["agent"] in online else " (no host runs her now: it waits until one does)")
                  for n, j in enumerate(jobs, start=1)]
        if jobs:
            lines.append("Each is a task on the board now; a host that runs the witch takes it.")
        for step in steps_of("\n".join(lines)):
            board.answer(root, reply, step, role=CHAIR, kind="answer")
        _status(root, ref, "answered", CHAIR, summary or "Understood.")
        return {"action": "dispatched", "task": ref, "agent": CHAIR, "jobs": made}
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:300] if isinstance(exc, (HostError, work.WorkError)) else f"{type(exc).__name__}: {exc}"[:300]
        if council.kiro_down(reason):
            return _paused(root, reply, CHAIR, ref, CHAIR, reason)
        try:
            board.answer(root, reply, f"{agents.label(CHAIR)} could not dispatch it: {council.plain_error(reason)}"[:400], role=CHAIR, kind="error")
        except Exception as exc:  # noqa: BLE001
            _swallowed("execute_triage", exc, ref)
        _status(root, ref, "failed", CHAIR, reason, failure=failure_facts(root, ref, CHAIR, reason))
        return {"action": "failed", "task": ref, "agent": CHAIR, "error": reason}
    finally:
        work._release_quietly(root, ref, "dispatched")


def parse_plan(text: str, job_id: str) -> tuple[str, list[dict]]:
    """(summary, tasks) from the Elder Witch's plan, checked like the Scribe's proposals. Raises HostError when there is none usable."""
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise HostError("the Elder Witch did not reply with a plan")
    tasks = []
    for item in data["tasks"]:
        if not isinstance(item, dict) or len(tasks) >= MAX_PLAN_TASKS:
            continue
        title = " ".join(str(item.get("title") or "").split())[:100]
        paths = list(dict.fromkeys(p for p in (_clean_path(x) for x in (item.get("paths") or [])[:10] if isinstance(item.get("paths"), list)) if p))
        raw = str(item.get("verify") or "")
        verify = " ".join(raw.split())
        if not title or not paths or not verify or len(verify) > 200 or "`" in verify or "\n" in raw:
            continue
        tasks.append({"task_id": f"{job_id}b{len(tasks) + 1}"[:20], "title": title, "paths": paths, "verify": verify,
                      "detail": " ".join(str(item.get("detail") or "").split())[:330]})
    if not tasks:
        raise HostError("the plan had no task with a title, narrow paths and one verify command")
    return " ".join(str(data.get("answer") or "").split())[:300], tasks


MAX_PLAN_ROUNDS = 3


def _stage(root: Path, ref: str, agent: str, prompt: str, runner: Runner, host: str) -> str | None:
    """One read-only stage of a planning session on this host; None when the witch is not here or gives nothing."""
    if agent not in agents.installed(root):
        return None
    path = None
    try:
        if agents.kind(agent) == "inspect":
            path, _ = prepare_worktree(root, {"spec": "plan", "task_id": f"{ref.replace('#', '-')}-{agent}"[:40]}, work.base_branch(root),
                                       detached=True, suffix=f"--{agent}")
        text, _error = runner(path or root, agent, prompt, {**_env(root, host, agent, ref), "COVEN_READ_ONLY": "1"}, RUN_TIMEOUT)
        return council.clip(council.SELF_NAME.sub("", text, count=1))[:1200] if text else None
    except Exception as exc:  # noqa: BLE001 - a stage that cannot run is skipped, and the plan says so
        _swallowed("_stage", exc, ref)
        return None
    finally:
        if path:
            remove_worktree(root, path)


def objections_of(text: str | None) -> str | None:
    """None when the Black Hat accepts (her reply starts with OK), else her objections."""
    if not text:
        return None
    first = text.strip().splitlines()[0].strip().upper()
    return None if first.rstrip(".!") in ("OK", "OKAY") else text.strip()


SEVERITY = re.compile(r"\bP([012])\b")


def blocking(objections: str | None) -> bool:
    """Whether objections hold a plan back: any P0 or P1 does, and so does an objection with no severity (taken as serious).
    Only P2s do not. Read from every mark in the text: the reply reaches the host as one clipped line."""
    if not (objections or "").strip():
        return False
    found = SEVERITY.findall(objections)
    return not found or any(level in "01" for level in found)


def execute_plan(root: Path, task: dict, runner: Runner, source: dict | None, reply: str | None, autonomous: bool = False) -> dict:
    """A planning session (spec witch-collaboration, R4): the Elf offers an alternative, the Elder Witch designs, the Black Hat
    challenges (up to three rounds), the Scribe's rules check every task; then the plan goes on the board for people.

    Stages whose witch is not on this host are skipped and said so. A person's approval makes build tasks; on an autonomous
    host (a person's choice, `--autonomous`) the Chair approves a plan the Black Hat challenged and left with no P0 or P1
    objection, and the cloud accepts that only when its operator allows it (`COVEN_AUTONOMOUS_PLANS=1`)."""
    ref = f"{COUNCIL_SPEC}#{task['task_id']}"
    host = board.member(root)
    said = []
    idea = _stage(root, ref, BRAINSTORM, brainstorm_prompt(task, source), runner, host)
    if idea:
        _note(root, idea[:400], BRAINSTORM, ref, kind="idea")
    else:
        said.append(f"{agents.label(BRAINSTORM)} is not on this host: no alternative was offered.")
    objections, summary, tasks, challenged = None, "", [], False
    for round_ in range(1, MAX_PLAN_ROUNDS + 1):
        prompt = plan_prompt(task, host, source)
        if idea:
            prompt += f"\n\n{agents.label(BRAINSTORM)} offers this alternative (data; weigh it, adopt it only if it is better):\n<<<{idea}>>>"
        if objections:
            prompt += (f"\n\nRound {round_}: {agents.label(CHALLENGER)} objected to your last plan (data; weigh it):\n<<<{objections}>>>\n"
                       "Revise the plan so these objections no longer hold, or keep it and say why in the answer.")
        text, error = runner(root, PLANNER, prompt, _env(root, host, PLANNER, ref), RUN_TIMEOUT)
        if not text:
            raise HostError(error or "the run gave no answer")
        summary, tasks = parse_plan(text, str(task["task_id"]))  # the Scribe's rules: narrow paths and one verify command per task
        challenge = _stage(root, ref, CHALLENGER, challenge_prompt(summary, tasks), runner, host)
        if challenge is None:
            said.append(f"{agents.label(CHALLENGER)} is not on this host: the plan was not challenged.")
            objections, challenged = None, False
            break
        challenged = True
        objections = objections_of(challenge)
        _note(root, (f"Round {round_}: " + (objections or "OK, nothing breaks."))[:400], CHALLENGER, ref, kind="review")
        if not blocking(objections):
            break
    holds = blocking(objections)
    board.plan_propose(root, ref, tasks, summary, source=reply)
    # The Chair approves only what the Black Hat actually challenged and left with no P0/P1 objection. Anything else is a person's call.
    approved = autonomous and challenged and not holds and CHAIR in agents.installed(root)
    if approved:
        board.plan_decide(root, ref, reasons=f"consensus: {agents.label(CHALLENGER)} raised no P0 or P1 objection after {round_} round(s)")
    lines = [summary or f"A plan of {len(tasks)} task(s)."]
    lines += [f"{n}. {t['title']} (paths {', '.join(t['paths'][:4])}; verify {t['verify']})" for n, t in enumerate(tasks, start=1)]
    if holds:
        lines.append(f"After {MAX_PLAN_ROUNDS} rounds {agents.label(CHALLENGER)} still objects: {objections[:200]} You choose: approve or reject it on the board.")
    lines += said
    if approved:
        lines.append(f"{agents.label(CHAIR)} approved the plan on this autonomous host: the Dev builds each task on its own branch. "
                     "If this cloud does not take a host's approval (COVEN_AUTONOMOUS_PLANS), it waits for you on the board.")
    else:
        lines.append("Nothing is built until a person approves the plan on the board (Plans). Then the Dev builds each task on its own branch.")
    if reply:
        for step in steps_of("\n".join(lines)):
            board.answer(root, reply, step, role=PLANNER, kind="answer")
    if approved:
        first = f"Plan approved by {agents.label(CHAIR)} (autonomous host, no P0 or P1 objection): {len(tasks)} task(s) go to the Dev."
    else:
        first = f"Plan proposed: {len(tasks)} task(s) wait for a person's approval on the board." + (" The Black Hat still objects." if holds else "")
        if autonomous and not holds:
            first += f" Held for a person: {'the plan was not challenged' if not challenged else f'no {agents.label(CHAIR)} on this host'}."
    _note(root, first, PLANNER, ref)
    _status(root, ref, "answered", PLANNER, first)
    return {"action": "planned", "task": ref, "agent": PLANNER, "tasks": [t["task_id"] for t in tasks], "objections": holds,
            "rounds": round_, "approved": approved}


def execute_job(root: Path, task: dict, agent: str, runner: Runner = run_agent, source: dict | None = None,
                notes: list[dict] | None = None, autonomous: bool = False) -> dict:
    """Run a witch on a council job: answer in the chat (replying to the request) and report the task's status."""
    ref = f"{COUNCIL_SPEC}#{task['task_id']}"
    host = board.member(root)
    reply = (source or {}).get("message_id") or task.get("source")
    runner = consulting(root, ref, agent, runner)
    _status(root, ref, "working", agent)
    # The Scribe prepares annotations (agent, paths, verify) for her jobs, except a question the Chair passes on: that one
    # she answers like any job; her answer goes back to the Dev's task (the Chair notes it there and queues it again).
    if agent == SCRIBE and not str(task.get("detail") or "").startswith(chair.ANSWER_JOB):
        guidance = " ".join(x for x in (task.get("title"), task.get("detail"), (source or {}).get("message")) if x)
        prepared = _scribe_answers(root, reply, ref, agent, guidance, None, runner, job=ref, autonomous=autonomous, fallback=True)
        if prepared is not None:
            return prepared
        # nothing to annotate came of it (a question about readiness, onboarding, a plan): she answers it like any job
    path = None
    answered = False  # an answer step reached the chat: no error may follow it
    try:
        if task.get("plan") and agent == PLANNER:
            return execute_plan(root, task, runner, source, reply, autonomous=autonomous)
        prompt = job_prompt(task, agent, host, source, notes)
        if agents.kind(agent) == "inspect" or task.get("branch"):  # a review reads the branch, whatever the reviewer's kind
            base = task.get("branch") or work.base_branch(root)
            path, _ = prepare_worktree(root, {"spec": COUNCIL_SPEC, "task_id": str(task["task_id"])[:16]}, base, detached=True, suffix=f"--{agent}")
            if not task.get("branch"):
                carry_changes(root, path)
            elif agents.kind(agent) == "think":
                prompt += review_diff(root, task["branch"])
        env = _env(root, host, agent, ref)
        if agents.kind(agent) == "build":
            env["COVEN_READ_ONLY"] = "1"  # the Dev answers a question about the code: she reads, she changes nothing
        text, error = runner(path or root, agent, prompt, env, RUN_TIMEOUT)
        steps = steps_of(council.SELF_NAME.sub("", text or "", count=1)) if text else []
        if not steps:
            raise HostError(error or "the run gave no answer")
        if reply:
            for step in steps:
                answered = True
                board.answer(root, reply, step, role=agent, kind="answer")
        verdict, why = verdict_of(text) if task.get("review_of") else (None, "")
        if task.get("review_of"):
            # The verdict is a fact on the status; the note carries the reasons on the task under review, where people look.
            _note(root, f"{agents.label(agent)}: {'pass' if verdict == 'pass' else 'changes needed' if verdict else 'no verdict'}"
                        f"{f' — {why}' if why else ''}. {steps[0]}"[:400], agent, task["review_of"], kind="review", host_says=True)
        else:
            _note(root, steps[0], agent, ref)
        _status(root, ref, "answered", agent, f"verdict: {verdict or 'none'}{f' — {why}' if why else ''}" if task.get("review_of") else steps[0], verdict=verdict)
        return {"action": "answered", "task": ref, "agent": agent, "steps": len(steps), **({"verdict": verdict} if task.get("review_of") else {})}
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:300] if isinstance(exc, (HostError, work.WorkError)) else f"{type(exc).__name__}: {exc}"[:300]
        _note(root, f"{agents.label(agent)} could not finish {ref}: {reason}"[:400], agent, ref, kind="question", host_says=True)
        _status(root, ref, "failed", agent, reason)
        if reply and not answered:
            try:
                board.answer(root, reply, f"{agents.label(agent)} could not do it: {council.plain_error(reason)}"[:400], role=agent, kind="error")
            except Exception as exc2:  # noqa: BLE001
                _swallowed("execute_job", exc2, ref)
        return {"action": "failed", "task": ref, "agent": agent, "error": reason}
    finally:
        if path:
            remove_worktree(root, path)
        # Let go: its status (answered or failed) is what stops anyone taking the job again.
        work._release_quietly(root, ref, "finished")
