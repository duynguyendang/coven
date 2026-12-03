"""The dispatcher: `Host` (slots, the Chair role, the tick, the run loop) and the reconcile at start-up."""

from __future__ import annotations

import secrets
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

from .. import agents, board, brief, chair, config, council, events, specmap, taskkey, work
from .branches import _Branches
from .build import _chat_reply, _send_outcome, execute, stall_report
from .common import CHAIR, CHAIR_RENEW_EVERY, COUNCIL_SPEC, DEFAULT_REVIEW_LIMIT, DEFAULT_SLOTS, PRESENCE_EVERY, RUN_TIMEOUT, Runner, SA, _RUNS, _forget, _note, _status, _swallowed, _update, load
from .git_ops import prunes_branches, remove_worktree, stop_leftover_runs
from .intake import _Intake
from .prompts import board_as_of, board_link, merge_blockers, sa_prompt
from .pushes import host_status, reconcile, reconcile_start
from .reviews import renumbered, verdict_of, widen
from .runner import _env, run_agent, run_cloud_agent


# ---------------------------------------------------------------------- the host


class Runs(dict):
    """The host's running futures, by ref, remembering when each one started (and, when known, for which witch)."""

    def __init__(self):
        super().__init__()
        self.started: dict[str, str] = {}
        self.agents: dict[str, str] = {}

    def __setitem__(self, ref, future):
        if ref not in self:
            self.started[ref] = events.now_iso()
        super().__setitem__(ref, future)

    def __delitem__(self, ref):
        super().__delitem__(ref)
        self.started.pop(ref, None)
        self.agents.pop(ref, None)

    def busy(self, agent: str) -> bool:
        """Whether `agent` already runs something on this host: a witch works one task at a time (other witches run
        beside her in the other slots); she takes the next one when this one is done."""
        return agent in self.agents.values()


class Host(_Intake, _Branches):
    """The dispatcher: a pool of `slots` agent runs, fed from the board."""

    def __init__(self, root: Path, slots: int = DEFAULT_SLOTS, review_limit: int = DEFAULT_REVIEW_LIMIT, runner: Runner = run_agent,
                 only: list[str] | None = None, out=print, clock=time.monotonic, sleep=time.sleep, kiro_web: str | None = None,
                 auto_merge: bool = False, autonomous: bool = False, prune: bool | None = None):
        # `kiro_web` lets this host run the tasks a person dispatched to Kiro Web; every other task runs here as before.
        self.kiro_web = kiro_web
        # Prune (a person's choice per host, `--prune-branches`): delete finished, fully merged coven/ branches by itself.
        # Without it the host still reports unmerged work, so a person can Merge and clean it from the web.
        self.prune = prunes_branches() if prune is None else prune
        self._pruned_at: float | None = None
        self._reported: list | None = None
        self._merged_said: set[str] = set()
        self._gone_said: set[str] = set()
        # Autonomous (a person's choice per host, `--autonomous`): auto-merge, the Chair approves consensus plans, and the host
        # merges the Scribe's witch-and-paths branches. Verify commands, holds and deadlocks still go to a person.
        self.autonomous = autonomous
        self._signoff_refused = False  # the cloud said no to an autonomous sign-off: ask again only in a new process
        self._signed: set[str] = set()  # council jobs this process signed off
        self._held_said: dict[str, str] = {}  # ref -> what the board was last told about its readiness (once per change)
        self.auto_merge = auto_merge or autonomous  # act on reviewers' verdicts: rework, or the Chair's decision and a qualified merge and push
        self.cloud_runner = run_cloud_agent(kiro_web, runner) if kiro_web else None
        self.root, self.slots, self.review_limit, self.out = root, max(1, slots), review_limit, out
        self.clock, self.sleep = clock, sleep
        # Kiro's models down: every run would fail the same way. Pause all dispatch, back off, try again by itself.
        self.kiro_down_until: float | None = None
        self._down_step = 0
        self.runner = self._watched(runner)
        have = agents.installed(root)
        self.installed = [a for a in have if not only or a in only]
        self.chair_held = False  # the Chair role runs only while this host holds the cloud's lease (spec autonomous-tasks, R3.1)
        self._chair_at: float | None = None
        self._chair_dispatch: chair.Dispatcher | None = None
        self._chair_sweep_at: float | None = None
        self._chair_view: dict = {}
        self.pool = ThreadPoolExecutor(max_workers=self.slots, thread_name_prefix="coven-agent")
        self.running: dict[str, Future] = Runs()  # stamps when each run started, for the witch monitor
        self.process = f"p_{secrets.token_hex(4)}"  # this process: two hosts that share an id still tell apart
        self._announced: tuple = ()
        self._drift_said: list[str] = []  # the last board-vs-tasks.md difference told, so it is told once
        self._in_base_sent: set[tuple[str, str, str]] = set()  # (ref, tip, base) already reported as in base
        self.host_id = config.host_id(root)
        self.attempts: dict[str, int] = {}  # ref -> runs of it the board has seen (`doer_attempts`), refreshed each tick
        self._presence_at: float | None = None
        self._recover()

    @property
    def can_run(self) -> list[str]:
        """The witches this host starts now: the Chair only while it holds the lease; the others always."""
        return [a for a in self.installed if a != CHAIR or self.chair_held]

    def _chair_refresh(self, force: bool = False) -> None:
        """Claim (or renew) the Chair lease every CHAIR_RENEW_EVERY seconds. A failed renewal stops the Chair role at once.
        A host without the Grey Witch never asks."""
        if CHAIR not in self.installed:
            return
        now = self.clock()
        if not force and self._chair_at is not None and now - self._chair_at < CHAIR_RENEW_EVERY:
            return
        self._chair_at = now
        try:
            self.chair_held = bool(board.chair_lease(self.root, "renew" if self.chair_held else "claim")["held"])
        except Exception as exc:  # noqa: BLE001 - cannot reach the cloud: the lease may lapse, so the role stops
            _swallowed("Host._chair_refresh", exc, None)
            self.chair_held = False

    def _chair_sweep(self, view: dict) -> list[dict]:
        """Every CHAIR_SWEEP_EVERY seconds, only while this host holds the lease: turn the board's findings into jobs (autonomous-tasks R3.3)."""
        if not self.chair_held:
            self._chair_dispatch = self._chair_sweep_at = None  # drop this host's memory; a later holder starts empty; only Scribe rounds come from the board
            return []
        now = self.clock()
        if self._chair_sweep_at is not None and now - self._chair_sweep_at < chair.SWEEP_EVERY:
            return []
        self._chair_sweep_at = now
        root = self.root
        if self._chair_dispatch is None:
            def create(job, title, agent, detail):
                # the task key is the job's own (16 hex, as the cloud requires), never a label: a bad key is refused
                key = taskkey.for_task(config.project_id(root), {"spec": COUNCIL_SPEC, "task_id": job})
                board.task_create(root, COUNCIL_SPEC, job, title, agent, detail, sender=CHAIR, key=key)

            def ask(ref, text):
                _note(root, text, CHAIR, ref, kind="question", host_says=True)
                # a task that came from the chat gets the question there too, as a reply to its message; no origin, no reply
                found = {f"{sp.get('spec')}#{t.get('task_id')}": t for sp in self._chair_view.get("specs") or [] for t in sp.get("tasks") or []}
                _chat_reply(root, (found.get(ref) or {}).get("source"), CHAIR, text, kind="answer")

            def send(ref, state, detail):
                _send_outcome(root, ref, state, CHAIR, detail=detail)

            def review(ref, why):
                _note(root, f"{why}; review wanted", CHAIR, ref, kind="review-wanted", host_says=True)

            def signoff(ref, why):
                board.signoff(root, [(ref, why)])

            def requeue(ref, why):
                board.task_status(root, ref, "queued", detail=why)

            def note(ref, text):
                _note(root, text, CHAIR, ref, kind="answer", host_says=True)
            self._chair_dispatch = chair.Dispatcher(create, ask, send, review, signoff if self.autonomous else None, clock=self.clock,
                                                    requeue=requeue, note=note, state_path=config.state_dir(Path(root)) / "chair.json")
        self._chair_view = view  # the questions below look a task's chat origin up in the view of this sweep
        try:
            return self._chair_dispatch.act(view, events.now_iso())
        except Exception as exc:  # noqa: BLE001 - a sweep is a courtesy; the next one tries again
            self.out(f"host: chair sweep failed: {exc}")
            return []

    def _chair_release(self) -> None:
        if CHAIR in self.installed and self.chair_held:
            self.chair_held = False
            try:
                board.chair_lease(self.root, "release")
            except Exception as exc:  # noqa: BLE001 - the lease lapses by itself
                _swallowed("Host._chair_release", exc, None)

    def _recover(self) -> None:
        """Runs a previous host process left `running` were cut off: free their tasks (a person can `coven host retry` them)."""
        for ref, record in load(self.root).items():
            if record.get("state") == "running":
                why = "the host restarted while the agent was running"
                work._release_quietly(self.root, ref, why)
                _update(self.root, ref, state="failed", error=why)
                # Say so on the board too: else it shows `working` forever. Cause `error` is transient: the Chair queues it again.
                _status(self.root, ref, "failed", record.get("agent") or agents.DEFAULT, why,
                        failure={"cause": "error", "summary": why, "next": "The Chair queues it again; else Retry it."})

    # -- bookkeeping each tick
    PAUSE_STEPS = (60, 120, 240, 480, 900)  # seconds: back off up to 15 minutes, then keep trying every 15

    def _watched(self, runner: Runner) -> Runner:
        """The runner, watched for Kiro being down: one failure pauses the host; one success ends the pause."""
        def watched(*args, **kwargs):
            text, error = runner(*args, **kwargs)
            if not text and council.kiro_down(error):
                wait = self.PAUSE_STEPS[min(self._down_step, len(self.PAUSE_STEPS) - 1)]
                if self.kiro_down_until is None or self.clock() >= self.kiro_down_until:
                    self._down_step += 1
                    self.kiro_down_until = self.clock() + wait
                    self.out(f"host: Kiro models are unavailable; pausing dispatch for {wait} s")
            elif text:
                if self.kiro_down_until is not None:
                    self.out("host: Kiro is back; dispatch resumes")
                self.kiro_down_until, self._down_step = None, 0
            return text, error
        for attr in ("cloud",):  # keep the markers other code reads off the runner
            if hasattr(runner, attr):
                setattr(watched, attr, getattr(runner, attr))
        return watched

    def paused(self) -> float:
        """Seconds left in a Kiro-down pause (0: not paused)."""
        if self.kiro_down_until is None:
            return 0.0
        return max(0.0, self.kiro_down_until - self.clock())

    def _reap(self) -> None:
        for ref, future in list(self.running.items()):
            if future.done():
                del self.running[ref]
                result = future.result()
                self.out(f"host: {result['agent']} {result['action']} {ref}" + (f" ({result.get('error')})" if result.get("error") else ""))
                if result.get("log"):
                    self.out(result["log"])

    def _release_finished(self, tasks: dict[str, dict], view: dict | None = None) -> list[str]:
        finished = []
        accepted = {f"{s.get('spec')}#{t.get('task_id')}" for s in (view or {}).get("specs") or [] for t in s.get("tasks") or []
                    if t.get("doer_state") == "done"}  # people clicked Mark done on the board
        for ref, record in load(self.root).items():
            if record.get("state") not in ("submitted", "answered") or ref in self.running:
                continue
            done = (tasks.get(ref) or {}).get("status") == "completed" or ref in accepted
            merged = record.get("state") == "submitted" and work._merged(self.root, record)
            if done or merged:
                report = stall_report(ref, record)
                if report:
                    self.out(report)
                work._release_quietly(self.root, ref, "done" if done else "merged")
                remove_worktree(self.root, record.get("worktree"))
                _forget(self.root, ref)
                finished.append(ref)
        return finished

    def _in_base(self, view: dict) -> list[str]:
        """Tell the board about a submitted coven/* branch whose tip is already in its base (a person merged it by hand).
        Once per tip and base; nothing more once the board shows the task done. Never blocks the tick."""
        acked = {f"{s.get('spec')}#{t.get('task_id')}" for s in view.get("specs") or [] for t in s.get("tasks") or []
                 if t.get("doer_state") == "done" or t.get("merged")}
        sent = []
        for ref, record in load(self.root).items():
            branch, base = str(record.get("branch") or ""), str(record.get("base") or "")
            if record.get("state") != "submitted" or not branch.startswith("coven/") or not base or ref in acked or ref in self.running:
                continue
            if not record.get("commits"):
                continue  # nothing was built on it: an empty branch is trivially "in" the base
            try:
                tip = work._git(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).strip()
                if not tip or (ref, tip, base) in self._in_base_sent:
                    continue
                inside = subprocess.run(["git", "merge-base", "--is-ancestor", tip, base], cwd=self.root, capture_output=True, check=False)
                if inside.returncode != 0:
                    continue
                board._member_event(self.root, "branch_in_base", {"task": ref, "branch": branch, "tip": tip, "base": base[:100]})
            except Exception as exc:  # noqa: BLE001 - a courtesy: try again next poll
                _swallowed("Host._in_base", exc, ref)
                continue
            self._in_base_sent.add((ref, tip, base))
            sent.append(ref)
        return sent

    def _merged_already(self, view: dict) -> list[str]:
        """A task the board still shows as submitted, from this host (or no host), that this host no longer has a record
        of, though its commit (`coven: <ref> …`) is already in the base: someone merged it by hand and the record was lost.
        Say so (task_merged, by a person), once; else it waits in review forever and blocks nobody but confuses everyone."""
        done = []
        try:
            base = work.base_branch(self.root)
        except work.WorkError:
            return done
        records = load(self.root)
        for sp in view.get("specs") or []:
            for t in sp.get("tasks") or []:
                ref = f"{sp.get('spec')}#{t.get('task_id')}"
                if (t.get("doer_state") != "submitted" or t.get("merged") or ref in records or ref in self.running
                        or t.get("branch_host") not in (None, self.host_id) or ref in self._merged_said):
                    continue
                sha = work._git(self.root, "log", base, "--format=%H", "-1", "--fixed-strings", f"--grep=coven: {ref} ", check=False).strip()
                branch = t.get("branch") or work.branch_for({"spec": sp.get("spec"), "task_id": t.get("task_id")})
                if not sha:
                    sha = self._merged_by_tree(ref, branch, base)
                if not sha:
                    continue
                self._merged_said.add(ref)
                try:
                    board.task_merged(self.root, ref, branch, sha[:40], base, [], "person", "merged by hand")
                except Exception as exc:  # noqa: BLE001 - said again by a later process
                    _swallowed("Host._merged_already", exc, ref)
                    continue
                self.out(f"host: {ref} is already in {base} at {sha[:7]} (merged by hand); the board is told")
                done.append(ref)
        return done

    def _merged_by_tree(self, ref: str, branch: str, base: str) -> str:
        """The base's tip when a hand merge left no `coven: <ref> ` commit in the base (a squash, say): the branch exists, has
        its own `coven: <ref> ` commit beyond its merge-base with the base, and merging it into the base changes nothing."""
        try:
            if not work._git(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).strip():
                return ""
            fork = work._git(self.root, "merge-base", base, f"refs/heads/{branch}", check=False).strip()
            if not fork or not work._git(self.root, "log", f"{fork}..refs/heads/{branch}", "--format=%H", "-1",
                                         "--fixed-strings", f"--grep=coven: {ref} ", check=False).strip():
                return ""
            done = subprocess.run(["git", "merge-tree", "--write-tree", base, f"refs/heads/{branch}"], cwd=self.root,
                                  capture_output=True, text=True, check=False)
            if done.returncode != 0:
                return ""
            tree = (done.stdout.split() or [""])[0]
            own = work._git(self.root, "rev-parse", "--verify", "--quiet", f"{base}^{{tree}}", check=False).strip()
            if not tree or tree != own:
                return ""
            return work._git(self.root, "rev-parse", base, check=False).strip()
        except Exception as exc:  # noqa: BLE001 - a courtesy: try again next poll
            _swallowed("Host._merged_by_tree", exc, ref)
            return ""

    def _waiting(self) -> int:
        """Branches of this host that wait for their reviewers or the Chair: at review_limit, the Dev takes nothing new.
        One held for a person (review_hold) is not counted: it waits for people, and the Dev's other work must not."""
        return sum(1 for r in load(self.root).values() if r.get("state") == "submitted" and not r.get("review_hold"))

    def _rework(self, chat: dict, notes: list[dict], tasks: dict[str, dict]) -> list[str]:
        started = []
        for ref, record in load(self.root).items():
            if len(self.running) >= self.slots:
                break
            if record.get("state") != "submitted" or ref in self.running or ref not in tasks or self.running.busy(record.get("agent") or agents.DEFAULT):
                continue
            if renumbered(record, tasks.get(ref)):
                continue  # _settle holds it with the reason
            said = work.feedback(self.root, record, chat, notes)
            if said:
                _update(self.root, ref, state="running")
                key = (_RUNS.get(ref) or (None, 0))[0] or taskkey.for_task(config.project_id(self.root), tasks[ref])
                _RUNS[ref] = (key, self.attempts.get(ref, 0) + 1)  # a rework is the next run of the same task
                self.out(f"host: {record['agent']} reworks {ref} ({len(said)} response(s))")
                self.running[ref] = self.pool.submit(execute, self.root, tasks[ref], record["agent"],
                                                  self.cloud_runner if record.get("via") == "kiro-web" and self.cloud_runner else self.runner,
                                                  said, notes, record.get("base"))
                self.running.agents[ref] = record["agent"]
                started.append(ref)
        return started

    def _context(self, chat: dict) -> dict:
        """What the Chair sees beside the message: the conversation, who is online, the open tasks."""
        from datetime import datetime, timezone

        try:
            view = board.read(self.root)
            self._view_seen = (view, datetime.now(timezone.utc))
        except board.BoardError:
            view = {}
            last = getattr(self, "_view_seen", None)
            if last:  # the board is unreachable: show the last view, with the time it was read
                view = last[0]
        seen_at = (getattr(self, "_view_seen", None) or (None, None))[1] if view else None
        online = set()
        for h in view.get("hosts") or []:
            online.update(h.get("agents") or [])
        online.update(self.can_run)
        states = {f"{s['spec']}#{t['task_id']}": t for s in view.get("specs") or [] for t in s.get("tasks") or []}
        local = specmap.load(self.root)
        parents = {t["parent"] for t in local.values() if t.get("parent")}
        tasks = []
        for ref, t in [*[(r, t) for r, t in local.items() if t["task_id"] not in parents and not t["done"]],
                       *[(r, t) for r, t in states.items() if r.startswith(f"{COUNCIL_SPEC}#") and t.get("status") != "completed"]]:
            seen = states.get(ref) or {}
            state = seen.get("doer_state") or ("held by " + seen["claimed_by"] if seen.get("claimed_by") else "")
            tasks.append(f"{ref} {t.get('title') or ''} (needs {agents.for_task(t)}{', ' + state if state else ''})")
        # Who has room: the Chair prefers a host with a free slot (spec multi-host, R4.1).
        capacity = {}
        for h in view.get("hosts") or []:
            free = h.get("free_slots")
            for a in h.get("agents") or []:
                capacity.setdefault(a, []).append(f"{h.get('host')} ({'?' if free is None else free} free)")
        # Ready build tasks that touch no common path: they can run at once (a person may send them to Kiro Web).
        try:
            ready_builds = [t for t in board.ready(self.root, view) if agents.for_task(t) == agents.DEFAULT]
        except Exception as exc:  # noqa: BLE001
            _swallowed("Host._context", exc, ref)
            ready_builds = []
        waiting = [f"{ref} on {r.get('branch')}: {r.get('review_hold') or ('in review' if r.get('review_jobs') else 'submitted')}"
                   for ref, r in sorted(load(self.root).items()) if r.get("state") == "submitted" and r.get("branch")]
        try:
            cloud_url, _token, project = board._cloud(self.root)
            link = board_link(cloud_url, project)
        except Exception as exc:  # noqa: BLE001
            _swallowed("Host._context", exc, ref)
            link = ""
        return {"messages": council.current_chat(chat.get("messages") or []), "online": sorted(online), "tasks": tasks, "capacity": capacity,
                "blockers": merge_blockers(view), "board_link": link, "board_as_of": board_as_of(seen_at),
                **({"board_at": seen_at.isoformat()} if seen_at else {}),
                "parallel": specmap.parallel_groups(ready_builds), "merge": {"auto": bool(self.auto_merge), "autonomous": bool(self.autonomous), "waiting": waiting[:10]}}

    def _claim(self, ref: str, task: dict, agent: str) -> dict:
        """Claim `task` for `agent` as the next run of it: the claim, and every event of the run, carry its key and attempt id."""
        attempt = self.attempts.get(ref, 0) + 1
        got = board.claim(self.root, task, agent=agent, attempt=attempt, process=self.process)
        _RUNS[ref] = (got.get("task_key") or taskkey.for_task(config.project_id(self.root), task), attempt)
        return got

    def _live(self) -> list[str]:
        """Refs of runs still going: in `self.running` and not finished (a finished run is gone from the heartbeat before
        `_reap` removes it). Whether the task closed meanwhile does not matter: a live run stays listed."""
        return sorted(ref for ref, future in list(self.running.items()) if not future.done())

    def monitor_runs(self) -> list[dict]:
        """This process's runs as the witch monitor shows them: ref, witch, start, run id. Never anything they say."""
        records = load(self.root)
        out = []
        for ref in self._live():
            run = {"ref": ref, "started_at": self.running.started.get(ref) or events.now_iso()}
            agent = (records.get(ref) or {}).get("agent") or self.running.agents.get(ref)
            if agent in agents.AGENTS:
                run["agent"] = agent
            key, attempt = _RUNS.get(ref) or (None, None)
            if key and attempt:
                run["attempt_id"] = taskkey.attempt_id(key, attempt)
            out.append(run)
        return out

    def presence(self, force: bool = False) -> None:
        # Announce on schedule, and at once when a run starts or ends, so the monitor follows within one tick.
        self._chair_refresh(force)
        changed = tuple(self._live()) != self._announced
        if force or changed or self._presence_at is None or self.clock() - self._presence_at >= PRESENCE_EVERY:
            self._announced = tuple(self._live())
            try:
                board.host_online(self.root, self.can_run, self.slots, self._live(), cloud=[self.kiro_web] if self.kiro_web else None,
                                  process=self.process, runs=self.monitor_runs())
            except Exception as exc:  # noqa: BLE001
                _swallowed("Host.presence", exc, None)
            self._presence_at = self.clock()

    def tick(self) -> dict:
        """One look at the board. Returns what changed. A run started here is announced before the tick ends."""
        try:
            return self._tick()
        finally:
            self.presence()  # only sends when the runs changed (or on schedule)

    def _wait(self, interval: float) -> None:
        """Wait out the interval between ticks, but announce at once when a run ends (the monitor and the stage follow)."""
        deadline = self.clock() + interval
        for _ in range(64):  # a bound, whatever the clock does
            left = deadline - self.clock()
            pending = list(self.running.values())
            if left <= 0:
                return
            if not pending:
                self.sleep(left)
                return
            done, _ = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
            if not done:
                return  # the interval passed with nothing finished
            self._reap()
            self.presence()

    def _tick(self) -> dict:
        self._reap()
        self.presence()
        board.renew_all(self.root, self.process)
        try:
            board.sync(self.root)
            view = board.read(self.root)
            chat = board.chat(self.root)
        except board.BoardError as exc:
            return {"offline": str(exc)[:200]}
        notes = view.get("notes") or []
        brief.update(self.root, view)
        self.attempts = {f"{sp.get('spec')}#{t.get('task_id')}": int(t.get("doer_attempts") or 0)
                         for sp in view.get("specs") or [] for t in sp.get("tasks") or []}
        tasks = specmap.load(self.root)
        # Plan tasks a person approved live on the board, not in tasks.md: settle and rework them the same way.
        tasks.update({ref: record["plan_task"] for ref, record in load(self.root).items() if record.get("plan_task")})
        tasks = {ref: widen(t, view) for ref, t in tasks.items()}  # with the paths people allowed beyond the declared ones
        self._requeued(view)
        pushed = self._pushes(view)  # a push needs no model: it goes on while paused
        accepted = self._accepts(view)  # nor does a person's Accept: merge, check, push
        self._in_base(view)  # before a merged branch is forgotten below
        self._merged_already(view)
        self._cleanup(view)  # no model either: finished branches go, unmerged work is listed for people
        self._branch_actions(view)  # a person's Merge or Discard of one branch, from the board
        if self.paused():
            # Kiro is down: start nothing that needs a model. Messages and tasks wait; the pause ends by itself.
            finished = self._release_finished(tasks, view)
            return {"finished": finished, "requests": [], "reworked": [], "taken": [], "running": sorted(self.running),
                    "paused": round(self.paused()), **({"pushed": pushed} if pushed else {}), **({"accepted": accepted} if accepted else {})}
        swept = self._chair_sweep(view) if not self.paused() else []
        settled = self._settle(view, chat, notes) if self.auto_merge else []
        signed = self._signoff(view) if self.autonomous else []
        finished = self._release_finished(tasks, view)
        waiting = self._waiting()
        asked = self._requests(chat, notes) + self._jobs(view, chat, notes, waiting)
        reworked = self._rework(chat, notes, tasks)
        waiting = self._waiting()
        taken = self._take(view, notes, waiting)
        self.presence()  # runs started in this tick: the monitor hears it now, not in a minute
        drifted = self._converge()
        return {"finished": finished, "requests": asked, "reworked": reworked, "taken": taken, "running": sorted(self.running),
                **({"pushed": pushed} if pushed else {}), **({"settled": settled} if settled else {}), **({"accepted": accepted} if accepted else {}),
                **({"signed": signed} if signed else {}), **({"swept": swept} if swept else {}), **({"drift": drifted} if drifted else {})}

    def _converge(self) -> list[str]:
        """S-01: the board shows what `tasks.md` says. The tick syncs first, then a merge or accept may tick a task; so look at
        the board again, and when it differs from the repo publish once more and look once more. Returns what still differs."""
        try:
            tasks = specmap.load(self.root)
            found = board.drift(tasks, board.read(self.root))
            # A merged-but-unticked task is not fixed by publishing: tasks.md is the open side. Say it, don't re-sync for it.
            if any(not f.endswith("the board says merged, tasks.md is open") for f in found):
                board.sync(self.root)
                found = board.drift(tasks, board.read(self.root))
        except board.BoardError:
            return []  # offline: the next tick tries again
        if found and found != self._drift_said:
            self.out("board differs from tasks.md: " + "; ".join(found[:5]))
        self._drift_said = found
        return found[:20]

    def _signoff(self, view: dict) -> list[str]:
        """An autonomous host's final sign-off, by the Elder Witch (FR-ST2, with the cloud operator's consent):
        verified no-ops (FR-H20) and this host's answered Q&A jobs close at once; another answered task gets one read-only SA check,
        and her `VERDICT: pass` closes it, her `changes` holds it for a person (said once). A refusing cloud is asked once per process."""
        if self._signoff_refused:
            return []
        me = board.member(self.root)
        items: list[tuple[str, str]] = []
        records = load(self.root)
        for ref, record in records.items():
            if record.get("state") == "answered" and record.get("no_change") and not record.get("signed_off") and ref not in self.running:
                items.append((ref, f"autonomous-signoff: verified no-op ({record['no_change']})"))
        for spec in view.get("specs") or []:
            if spec.get("spec") != COUNCIL_SPEC:
                continue
            for t in spec.get("tasks") or []:
                ref = f"{COUNCIL_SPEC}#{t.get('task_id')}"
                if (t.get("expects") == "answer" and t.get("doer_state") == "answered" and t.get("doer_host") == me
                        and t.get("delivery") == "answered" and ref not in self._signed):
                    items.append((ref, "autonomous-signoff: answered"))
        checked = None
        if SA in self.can_run and not self.paused():
            for ref, record in records.items():
                if (record.get("state") == "answered" and not record.get("no_change") and not record.get("sa") and record.get("answer")
                        and ref not in self.running and not ref.startswith(("chat#", f"{COUNCIL_SPEC}#"))):
                    checked = ref
                    text, error = self.runner(self.root, SA, sa_prompt(ref, (specmap.load(self.root).get(ref) or {}).get("title") or ref, record["answer"]),
                                              {**_env(self.root, me, SA, ref), "COVEN_READ_ONLY": "1"}, RUN_TIMEOUT)
                    verdict, why = verdict_of(text)
                    _update(self.root, ref, sa=verdict or "none")
                    if verdict == "pass":
                        items.append((ref, f"sa-approved: {agents.label(SA)} signed off the answer"))
                    else:
                        _note(self.root, f"{agents.label(SA)} holds {ref} for a person: {why or error or 'no verdict given'}"[:400], SA, ref, kind="question", host_says=True)
                    break  # one model run per tick
        if not items:
            return []
        try:
            sent = board.signoff(self.root, items)
        except (board.BoardError, ValueError) as exc:
            self.out(f"host: sign-off not sent ({exc})")
            return []
        refused = {r["task"] for r in sent["rejected"]}
        if refused and not sent["accepted"]:
            self._signoff_refused = True
            self.out("host: the cloud refuses an autonomous sign-off (set COVEN_AUTONOMOUS_SIGNOFF=1 or COVEN_AUTONOMOUS_PLANS=1 on it); "
                     "answered tasks wait for a person" + (f" ({checked} was checked by the SA)" if checked else ""))
        done = [ref for ref, _ in items if ref not in refused]
        for ref in done:
            self._signed.add(ref)
            if ref in records:
                _update(self.root, ref, signed_off=True)
        return done

    def run(self, once: bool = False, interval: float = 15.0) -> dict:
        """Tick until stopped. With `once`: one tick, then wait for the runs it started and settle them."""
        stopped = stop_leftover_runs(self.root)
        if stopped:
            self.out(f"host: stopped {stopped} kiro-cli run(s) an earlier host process of this working copy left running")
        self.presence(force=True)
        try:
            from .. import logs

            refused = logs.recent_rejected(self.root)
            if refused:
                self.out("host: " + logs.refused_line(refused))
        except Exception as exc:  # noqa: BLE001 - a diagnostic line; the host runs
            self.out(f"host: refused-event check skipped ({str(exc)[:160]})")
        try:
            start = reconcile_start(self.root)
            self.out(f"host: reconcile: closed {start['closed']}, resent {start['resent']}, failed {start['failed']}"
                     + (f"; undecided: {', '.join(start['undecided'])}" if start["undecided"] else ""))
        except Exception as exc:  # noqa: BLE001 - the records wait; the host runs
            self.out(f"host: reconcile skipped ({str(exc)[:160]})")
        if self.autonomous and not once:
            # Clear the In review backlog this host may close itself (the cloud decides whether it takes the sign-off).
            try:
                done = reconcile(self.root)
                if done["candidates"]:
                    self.out(f"host: reconcile: {done['reconciled']} of {done['candidates']} In review task(s) closed by the SA's sign-off"
                             + (f"; {done['refused']} refused by the cloud ({'; '.join(done['problems'])})" if done["refused"] else ""))
            except Exception as exc:  # noqa: BLE001 - the backlog waits; the host runs
                self.out(f"host: reconcile skipped ({str(exc)[:160]})")
        try:
            while True:
                result = self.tick()
                if once:
                    for future in list(self.running.values()):
                        future.result()
                    self._reap()
                    self.presence()
                    return result
                self._wait(interval)
        finally:
            self._chair_release()
            if not once:
                ended = council.stop_runs()  # nothing runs on, unwatched, after the host stops: no duplicate when it restarts
                if ended:
                    self.out(f"host: stopped {ended} run(s) on the way out; their tasks are queued again at the next start")
            self.pool.shutdown(wait=not once)

    def status(self) -> dict:
        return host_status(self.root, self.can_run, self.slots)
