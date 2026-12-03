"""The part of `Host` that looks for work: chat requests, council jobs, tasks to take, the readiness gate and settling a finished run."""

from __future__ import annotations

import json

from .. import agents, board, config, council, events, ready, specmap, taskkey, work
from .build import _send_outcome, execute
from .common import CHAIR, COUNCIL_SPEC, HostError, _RUNS, _forget, _note, _swallowed, _update, load, marked_done
from .git_ops import MAX_TAKEOVERS, _drop_unused_branch, remove_worktree
from .prompts import REQUEST_SPEC, request_ref
from .pushes import RETRYABLE
from .requests import execute_job, execute_request, open_requests, request_agent
from .reviews import _hold, ask_reviews, live_refs, plan_waits_for, renumbered, settle_reviews, widen
from .runner import forget_sessions


class _Intake:
    """The part of `Host` that looks for work: chat requests, council jobs, tasks to take, the readiness gate and settling a finished run."""

    def _requests(self, chat: dict, notes: list[dict]) -> list[str]:
        """Chat requests addressed to a witch this host runs: claim, then run her on it."""
        started = []
        handled = council.answered(self.root)  # answered here already, even if the reply is still on its way
        for message in open_requests(chat):
            if message["message_id"] in handled:
                continue
            if len(self.running) >= self.slots:
                break
            agent, ref = request_agent(message), request_ref(message)
            if agent not in self.can_run or ref in self.running or self.running.busy(agent):
                continue
            try:
                self._claim(ref, {"spec": REQUEST_SPEC, "task_id": message["message_id"], "paths": []}, agent)
            except board.BoardError as exc:
                body = exc.body if isinstance(exc.body, dict) else {}
                if exc.status == 409 and str(body.get("reason") or "").startswith("chat "):
                    # Another host's run is working or answered it (the lease moved): skip it, say so once per request and reason.
                    said = self.__dict__.setdefault("_chat_refused", set())  # (ref, reason) already logged by this host
                    if (ref, body["reason"]) not in said:
                        said.add((ref, body["reason"]))
                        self.out(f"host: request {ref} left to another host, which holds or has answered it ({body['reason']})")
                elif exc.status != 409:
                    self.out(f"host: cannot claim request {ref}: {exc}")
                continue
            self.out(f"host: {agents.label(agent)} takes a request from {message.get('author')}: {message.get('message', '')[:60]}")
            self.running[ref] = self.pool.submit(execute_request, self.root, message, agent, self.runner, notes, self._context(chat), autonomous=self.autonomous)
            self.running.agents[ref] = agent
            started.append(ref)
        return started

    def _has_branch(self, branch: str) -> bool:
        """A review job runs where its branch is: here already, or on origin (a Kiro Web build)."""
        if work._git(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
            return True
        fetched = work.git_run(self.root, "fetch", config.remote(self.root), f"{branch}:{branch}", timeout=work.GIT_NETWORK_TIMEOUT)
        return fetched.returncode == 0

    def _build_job(self, task: dict, notes: list[dict], waiting: int) -> str | None:
        """A plan task a person approved: the Dev builds it like a spec task (locally, or in Kiro Web if a person dispatched it)."""
        ref = f"{COUNCIL_SPEC}#{task['task_id']}"
        if ref in load(self.root) or waiting >= self.review_limit or agents.DEFAULT not in self.can_run:
            return None
        cloud = task.get("dispatch_via") == "kiro-web"
        if cloud and not self.cloud_runner:
            return None  # a person chose Kiro Web: wait for a host that is set up for it
        item = {"spec": COUNCIL_SPEC, "task_id": str(task["task_id"]), "title": task.get("title"),
                "paths": list(dict.fromkeys([*(task.get("paths") or []), *(task.get("extra_paths") or [])])),
                "verify": task.get("verify"), "detail": task.get("detail"), "from_plan": task.get("from_plan"), "source": task.get("source"),
                "task_key": task.get("task_key"),
                "done": False, "line": None}
        try:
            self._claim(ref, item, agents.DEFAULT)
        except board.BoardError as exc:
            if exc.status != 409:
                self.out(f"host: cannot claim {ref}: {exc}")
            return None
        _update(self.root, ref, task=ref, agent=agents.DEFAULT, kind="build", state="running", started_at=events.now_iso(), plan_task=item)
        self.out(f"host: {agents.label(agents.DEFAULT)} builds {ref} {task.get('title') or ''} (approved by {task.get('approved_by') or 'a person'})")
        self.running[ref] = self.pool.submit(execute, self.root, item, agents.DEFAULT, self.cloud_runner if cloud else self.runner, None, notes, None)
        self.running.agents[ref] = agents.DEFAULT
        return ref

    def _jobs(self, view: dict, chat: dict, notes: list[dict], waiting: int = 0) -> list[str]:
        """Council jobs (made by the Chair) for a witch this host runs: claim, then run her on it. Approved plan tasks go to the Dev."""
        started = []
        messages = {m.get("message_id"): m for m in chat.get("messages") or []}
        live = live_refs(view)
        tasks_by_ref = {f"{sp.get('spec')}#{t.get('task_id')}": t for sp in view.get("specs") or [] for t in sp.get("tasks") or []}
        for spec in view.get("specs") or []:
            if spec.get("spec") != COUNCIL_SPEC:
                continue
            for task in spec.get("tasks") or []:
                ref = f"{COUNCIL_SPEC}#{task['task_id']}"
                agent = agents.resolve(task.get("agent"))
                if len(self.running) >= self.slots:
                    return started
                # `working` with no live claim and no live run anywhere: its host stopped or died; the job is free again.
                orphaned = (task.get("doer_state") == "working" and not task.get("claimed_by") and ref not in live) or (
                    bool(task.get("orphaned")) and int(task.get("takeovers") or 0) < MAX_TAKEOVERS)
                if ((task.get("doer_state") in ("answered", "failed", "done", "submitted", "working", "replaced", "held",
                                                 "needs_clarification", "needs_split") and not orphaned) or task.get("claimed_by")
                        or task.get("status") == "completed" or ref in self.running or not agent or agent not in self.can_run
                        or self.running.busy(agent)):  # a witch works one task at a time
                    continue
                if task.get("from_plan") and plan_waits_for(view, ref):
                    continue  # its plan's earlier step is not done yet: it is built on top of that, not beside it
                if agents.kind(agent) == "build" and task.get("expects") == "answer" and not task.get("from_plan"):
                    pass  # a question for the Dev about the code: answered read-only like any job (below)
                elif agents.kind(agent) == "build":
                    # Only a task the cloud made from a person's approval of a plan; never one a relay wrote.
                    if task.get("from_plan") and task.get("approved_by") and task.get("paths") and task.get("verify"):
                        got = self._build_job(task, notes, waiting)
                        if got:
                            started.append(got)
                            waiting += 1
                    continue
                if task.get("branch") and not self._has_branch(task["branch"]):
                    under = tasks_by_ref.get(str(task.get("review_of") or ""))
                    closed = under is None or under.get("status") == "completed" or under.get("merged") or under.get("doer_state") in ("done", "merged", "replaced", "abandoned")
                    if (closed or under.get("branch_host") in (None, self.host_id)) and ref not in self._gone_said:
                        # nobody has the branch any more (the task closed, or this host was its home): it can never be
                        # reviewed; close the job, so it does not wait in review forever
                        self._gone_said.add(ref)
                        _send_outcome(self.root, ref, "replaced", agent, detail="its branch is gone: nothing left to review")
                    continue  # else its branch is on another host: that host reviews it
                try:
                    self._claim(ref, {"spec": COUNCIL_SPEC, "task_id": task["task_id"], "paths": [], "task_key": task.get("task_key")}, agent)
                except board.BoardError as exc:
                    if exc.status != 409:
                        self.out(f"host: cannot claim {ref}: {exc}")
                    continue
                self.out(f"host: {agents.label(agent)} takes job {ref} {task.get('title') or ''}")
                self.running[ref] = self.pool.submit(execute_job, self.root, task, agent, self.runner, messages.get(task.get("source")), notes, autonomous=self.autonomous)
                self.running.agents[ref] = agent
                started.append(ref)
        return started

    def _take(self, view: dict, notes: list[dict], waiting: int) -> list[str]:
        started = []
        known = load(self.root)
        # A task whose host went silent (the cloud's `orphaned`: no live claim, its host offline for takeover_seconds) is
        # taken over as a new attempt, from a fresh checkout here, at most MAX_TAKEOVERS times (autonomous-tasks R8, task 17).
        orphans = {f"{sp.get('spec')}#{t.get('task_id')}": t for sp in view.get("specs") or [] for t in sp.get("tasks") or []
                   if t.get("orphaned") and int(t.get("takeovers") or 0) < MAX_TAKEOVERS}
        ready = [t for t in board.ready(self.root, view) if f"{t['spec']}#{t['task_id']}" not in known or f"{t['spec']}#{t['task_id']}" in orphans]
        dispatched = {f"{sp.get('spec')}#{t.get('task_id')}" for sp in view.get("specs") or [] for t in sp.get("tasks") or []
                      if t.get("dispatch_via") == "kiro-web"}
        branch_hosts = {f"{sp.get('spec')}#{t.get('task_id')}": t.get("branch_host") for sp in view.get("specs") or [] for t in sp.get("tasks") or []
                        if t.get("branch_host") and t.get("doer_state") in ("submitted", "working", "failed")}
        ready.sort(key=lambda t: agents.for_task(t) == agents.DEFAULT)  # tasks that ask for a specific agent first (stable)
        for task in ready:
            task = widen(task, view)
            if len(self.running) >= self.slots or waiting >= self.review_limit:
                break
            agent = agents.for_task(task)
            ref = f"{task['spec']}#{task['task_id']}"
            if agent not in self.can_run or self.running.busy(agent):
                continue  # not here, or she is on another task: she takes this one when that one is done
            elsewhere = branch_hosts.get(ref)
            if elsewhere and elsewhere != self.host_id and ref not in orphans:
                continue  # its commits are on another host (nothing pushes): only that host reworks it, while it is alive
            cloud = ref in dispatched and agents.kind(agent) == "build"
            if cloud and not self.cloud_runner:
                continue  # a person chose Kiro Web: wait for a host that is set up for it, never run it here instead
            if marked_done(self.root, ref):
                continue  # a person marked it done since the view was read
            gate = self._gate(ref, task, agent, view)
            if gate is None:
                continue  # held: the board has been told why
            try:
                self._claim(ref, task, agent)
            except board.BoardError as exc:
                if exc.status != 409:
                    self.out(f"host: cannot claim {ref}: {exc}")
                continue
            if ref in orphans:
                gone = orphans[ref]
                if ref in known and known[ref].get("state") != "running":
                    _forget(self.root, ref)  # this host's own old record of it: the new attempt replaces it (its branch stays)
                self.out(f"host: takes over {ref} from {gone.get('doer_host') or 'a host'} (offline since {gone.get('orphaned_since') or 'a while'})")
            _update(self.root, ref, task=ref, agent=agent, kind=agents.kind(agent), state="running", started_at=events.now_iso(),
                    title=task.get("title"))
            self.out(f"host: {agents.label(agent)} takes {ref} {task.get('title') or ''}")
            self.running[ref] = self.pool.submit(execute, self.root, task, agent, self.cloud_runner if cloud else self.runner, None, notes, None)
            self.running.agents[ref] = agent
            started.append(ref)
        return started

    def _gate(self, ref: str, task: dict, agent: str, view: dict) -> bool | None:
        """The readiness gate for a build task (R4.2, R4.5). True: ready, claim it. None: held, and the board was told once.
        A council task from the cloud has no tasks.md fields: only its title, detail, paths and verify are checked."""
        if agents.kind(agent) != "build":
            return True
        if task.get("spec") != COUNCIL_SPEC and not task.get("goal"):
            # Not written in the ready format (no `Goal:`): it runs as before. Holding it would be a dead end, since no witch
            # here writes tasks.md; a spec opts in by writing its subtasks with the ready fields (R4.1).
            return True
        if task.get("spec") == COUNCIL_SPEC:
            names = {"title": "title", "detail": "detail", "paths": "paths", "verify": "verify"}
            missing = [n for n in names if not task.get(n)]
            result = {"ready": not missing, "missing": missing, "why": {}, "already_done": False}
        else:
            open_refs = set(self.running) | {r for r, rec in load(self.root).items() if rec.get("state") in ("running", "submitted")}
            others = [t for r, t in specmap.load(self.root).items() if r in open_refs]
            try:
                result = ready.check(self.root, task, work.base_branch(self.root), others, sorted(self.can_run))
            except Exception as exc:  # noqa: BLE001 - a gate that cannot run must not hold the board forever
                self.out(f"host: readiness check of {ref} failed ({str(exc)[:160]}); taking it")
                return True
        if result["ready"]:
            shown = next((t.get("ready") for sp in view.get("specs") or [] if sp.get("spec") == task.get("spec")
                          for t in sp.get("tasks") or [] if str(t.get("task_id")) == str(task.get("task_id"))), None)
            if self._held_said.pop(ref, None) is not None or shown == "no":
                try:  # the board shows it held: say it is ready now, with the claim that follows
                    board.task_status(self.root, ref, "working", agent=agent, ready="yes")
                except Exception as exc:  # noqa: BLE001 - a courtesy; the claim follows
                    _swallowed("Host._gate", exc, ref)
            return True
        signature = json.dumps([result["missing"], result["already_done"]])
        if self._held_said.get(ref) != signature:
            self._held_said[ref] = signature
            done = result["already_done"]
            summary = "its verify already passes on the base branch" if done else "not ready: " + ", ".join(result["missing"][:5])
            try:
                board.task_status(self.root, ref, "held", agent=agent, detail=summary, ready="no", missing=result["missing"])
            except Exception as exc:  # noqa: BLE001
                _swallowed("Host._gate", exc, ref)
            if done:
                _note(self.root, f"{ref}: its verify already passes on the base branch, so the Dev was not started. Is it already done?",
                      CHAIR, ref, kind="question", host_says=True)
            self.out(f"host: holds {ref}: {summary}")
        return None

    def _reworker(self, record: dict, tasks: dict, notes: list[dict]):
        """The rework of a submitted build: the Dev runs again on her branch with what was said (a review, the Chair's
        report of a merge that broke), in the pool, like a first build."""
        def rework(task_ref: str, said: list[dict]) -> None:
            _update(self.root, task_ref, state="running")
            key = (_RUNS.get(task_ref) or (None, 0))[0] or taskkey.for_task(config.project_id(self.root), tasks[task_ref])
            _RUNS[task_ref] = (key, self.attempts.get(task_ref, 0) + 1)
            self.running[task_ref] = self.pool.submit(execute, self.root, tasks[task_ref], record["agent"],
                                                      self.cloud_runner if record.get("via") == "kiro-web" and self.cloud_runner else self.runner,
                                                      said, notes, record.get("base"))
        return rework

    def _settle(self, view: dict, chat: dict, notes: list[dict]) -> list[dict]:
        """Auto-merge: act on the verdicts of each submitted build this host holds."""
        tasks = specmap.load(self.root)
        tasks.update({ref: r["plan_task"] for ref, r in load(self.root).items() if r.get("plan_task")})
        done = []
        for ref, record in load(self.root).items():
            if record.get("state") != "submitted" or record.get("kind") != "build" or ref in self.running or ref not in tasks:
                continue
            moved = renumbered(record, tasks.get(ref))
            if moved:
                if not record.get("review_hold"):
                    _hold(self.root, ref, record, moved)  # neither merged nor reworked as the wrong task: a person decides
                    forget_sessions(self.root, ref)
                continue

            rework = self._reworker(record, tasks, notes)
            try:
                result = settle_reviews(self.root, ref, record, view, chat, notes, self.runner, rework,
                                        lambda round_, record=record, ref=ref: ask_reviews(self.root, tasks[ref], record["branch"], round_))
            except (work.WorkError, HostError, OSError) as exc:
                result = _hold(self.root, ref, record, str(exc)[:200])
            if result:
                self.out(f"host: auto-merge {result['action']} {ref}" + (f" ({result.get('why')})" if result.get("why") else ""))
                done.append(result)
        return done

    def _requeued(self, view: dict) -> list[str]:
        """A person pressed Retry: forget this host's stopped run (failed, or one that asked or split) so the task can be taken again."""
        queued = {f"{s.get('spec')}#{t.get('task_id')}" for s in view.get("specs") or [] for t in s.get("tasks") or [] if t.get("doer_state") == "queued"}
        let_go = []
        for ref, record in load(self.root).items():
            if ref in queued and record.get("state") in RETRYABLE and ref not in self.running:
                remove_worktree(self.root, record.get("worktree"))
                _drop_unused_branch(self.root, record)
                _forget(self.root, ref)
                let_go.append(ref)
        return let_go
