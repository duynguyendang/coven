"""The part of `Host` that acts on branches at a person's request: push, Accept and merge, merge or discard a branch, and cleanup."""

from __future__ import annotations

import subprocess

from .. import agents, board, config, specmap, work
from .common import CHAIR, _forget, _note, _swallowed, load, short_text
from .git_ops import PRUNE_EVERY, _branch_tasks, _closed_on_board, _worktrees, drop_branch, merge_into_base, prune_branches, remove_worktree
from .pushes import _handled_pushes, _remember_push, push_branch
from .reviews import merge_qualified, renumbered, review_state, stale_reviews
from .runner import forget_sessions


class _Branches:
    """The part of `Host` that acts on branches at a person's request: push, Accept and merge, merge or discard a branch, and cleanup."""

    def _pushes(self, view: dict) -> list[str]:
        """Push a branch only because a person asked this host to (spec multi-host, R2.3). Once per request; never anything else."""
        done = []
        handled = set(_handled_pushes(self.root))
        for sp in view.get("specs") or []:
            for t in sp.get("tasks") or []:
                push = t.get("push") or {}
                ref = f"{sp.get('spec')}#{t.get('task_id')}"
                if push.get("state") != "requested" or push.get("host_id") != self.host_id or push.get("request_id") in handled:
                    continue
                branch = str(push.get("branch") or "")
                record = load(self.root).get(ref) or {}
                ok, detail = push_branch(self.root, branch, record.get("branch"))
                handled.add(push.get("request_id"))
                _remember_push(self.root, push.get("request_id"))
                try:
                    board.push_done(self.root, ref, branch, ok, detail)
                except Exception as exc:  # noqa: BLE001
                    _swallowed("Host._pushes", exc, ref)
                self.out(f"host: pushed {branch} for {ref} because {push.get('by') or 'a person'} asked" if ok else f"host: could not push {branch}: {detail}")
                done.append(ref)
        return done

    def _accepts(self, view: dict) -> list[dict]:
        """A person's final evaluation of a branch this host holds. Accept: merge it under the auto-merge checks
        (clean merge, the project check on the merged tree) and push the base. Request changes: the reason is a review
        note on the task, which the rework reads; nothing to do here. Once per request, also after a restart."""
        done = []
        handled = set(_handled_pushes(self.root))  # one file for the person's requests this host acted on
        for sp in view.get("specs") or []:
            for t in sp.get("tasks") or []:
                accept = t.get("accept") or {}
                ref = f"{sp.get('spec')}#{t.get('task_id')}"
                if accept.get("state") != "requested" or accept.get("host_id") != self.host_id or accept.get("request_id") in handled:
                    continue
                if ref in self.running:
                    continue  # a rework or a review runs on it now: next tick
                handled.add(accept.get("request_id"))
                request_id = accept.get("request_id")
                _remember_push(self.root, request_id)
                if accept.get("decision") == "discard":
                    done.append(self._discard(ref, accept, view, request_id))
                    continue
                if accept.get("decision") != "accept":
                    continue
                record = load(self.root).get(ref) or {}
                if record.get("state") != "submitted" and accept.get("branch") and self._unmerged_here(accept["branch"]):
                    # Merge and clean: a finished task's branch with commits not in the base. The same checks as any Accept.
                    try:
                        base = work.base_branch(self.root)
                    except work.WorkError as exc:
                        self._accept_progress(ref, request_id, "held", str(exc)[:200])
                        continue
                    record = {**record, "branch": accept["branch"], "base": base, "state": "submitted",
                              "worktree": (_worktrees(self.root).get(accept["branch"]) or [None])[0],
                              "agent": record.get("agent") or agents.DEFAULT}
                if record.get("state") != "submitted" or not record.get("branch"):
                    why = "this host holds no submitted branch of it any more"
                    _note(self.root, f"{ref}: {accept.get('by') or 'a person'} accepted it, but {why}.",
                          CHAIR, ref, kind="question", host_says=True)
                    self._accept_progress(ref, request_id, "held", why)
                    continue
                moved = renumbered(record, specmap.load(self.root).get(ref))
                if moved:
                    self._accept_progress(ref, request_id, "held", moved)
                    continue
                if accept.get("branch") and record.get("branch") != accept.get("branch"):
                    why = f"the accepted branch {accept.get('branch')} is not the one this host holds ({record.get('branch')})"
                    self._accept_progress(ref, request_id, "held", why)
                    continue
                reviews = review_state(view, record.get("review_jobs") or [])
                old = set(stale_reviews(self.root, record, list(reviews)))  # a pass on an earlier tip does not count
                passed = [r.get("agent") or "" for j, r in reviews.items() if r.get("verdict") == "pass" and r.get("agent") and j not in old]
                self.out(f"host: {accept.get('by') or 'a person'} accepted {ref}: merging {record['branch']}")
                self._accept_progress(ref, request_id, "merging")
                try:
                    tasks = specmap.load(self.root)
                    tasks.update({r: x["plan_task"] for r, x in load(self.root).items() if x.get("plan_task")})
                    # a task's own branch can go back to the Dev when the merge breaks; a finished task's leftover branch cannot
                    rework = self._reworker(record, tasks, []) if ref in tasks and (load(self.root).get(ref) or {}).get("state") == "submitted" else None
                    result = merge_qualified(self.root, ref, record, passed, decided_by="person", author=accept.get("by"), rework=rework)
                except Exception as e:  # noqa: BLE001 - a crashed merge must not leave the accept dead
                    self._accept_progress(ref, request_id, "held", f"the merge failed: {short_text(e, 200)}")
                    raise
                if result.get("action") in ("held", "rework"):
                    self._accept_progress(ref, request_id, "held", result.get("why"))
                done.append(result)
        return done

    def _discard(self, ref: str, accept: dict, view: dict, request_id: str | None) -> dict:
        """A person discards a finished task's unmerged branch (it would not merge, or the work is not wanted): keep a git
        bundle of it in .coven/archive, then delete it here and on origin. Only a branch this host lists as unmerged work."""
        branch = str(accept.get("branch") or "")
        task = next((t for sp in view.get("specs") or [] for t in sp.get("tasks") or [] if f"{sp.get('spec')}#{t.get('task_id')}" == ref), {})
        if not self._unmerged_here(branch) or not _closed_on_board(task) or ref in self.running:
            why = f"{branch or 'the branch'} is not a finished task's unmerged branch on this host"
            self._accept_progress(ref, request_id, "held", why)
            return {"action": "held", "task": ref, "why": why}
        archive = config.coven_dir(self.root) / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        tip = work._git(self.root, "rev-parse", "--short", branch, check=False).strip()
        bundle = archive / f"{branch.removeprefix('coven/')}-{tip}.bundle"
        made = subprocess.run(["git", "bundle", "create", str(bundle), branch], cwd=self.root, capture_output=True, text=True, check=False)
        if made.returncode != 0:
            why = f"could not keep a bundle of {branch}: {short_text(made.stderr, 160)}"
            self._accept_progress(ref, request_id, "held", why)
            return {"action": "held", "task": ref, "why": why}
        for path in _worktrees(self.root).get(branch, []):
            remove_worktree(self.root, path)
        drop_branch(self.root, branch, bool(config.remote(self.root)) and bool(work._git(self.root, "remote", check=False)))
        _forget(self.root, ref)
        _note(self.root, f"{accept.get('by') or 'A person'} discarded {branch} ({ref}); a copy is kept on {board.member(self.root)} "
                         f"in .coven/archive/{bundle.name} (`git fetch {bundle.name} {branch}` brings it back).", CHAIR, ref, kind="note", host_says=True)
        self.out(f"host: discarded {branch} ({ref}); bundle in .coven/archive/{bundle.name}")
        self._cleanup(view, force=True)  # the board's unmerged list drops it now
        return {"action": "discarded", "task": ref, "branch": branch, "bundle": str(bundle)}

    def _branch_actions(self, view: dict) -> list[dict]:
        """A person's Merge or Discard of one branch this host listed (POST /v1/board/branch), by its name: a task's branch,
        or one with no task (a Scribe prep branch, a task that left the board). Merge: the Accept checks (clean merge,
        the merge check on the merged tree), push the base, delete the branch. Discard: a git bundle in .coven/archive,
        then delete it here and on origin. Once per request, also after a restart. Never a branch in use."""
        done = []
        handled = set(_handled_pushes(self.root))
        refs = _branch_tasks(self.root, view)
        for act in view.get("branch_actions") or []:
            if act.get("state") != "requested" or act.get("host_id") != self.host_id or act.get("request_id") in handled:
                continue
            branch, rid = str(act.get("branch") or ""), str(act.get("request_id") or "")
            ref = refs.get(branch)
            if ref and ref in self.running:
                continue  # in use now: next tick
            handled.add(rid)
            _remember_push(self.root, rid)
            result = self._do_branch_action(branch, ref, act)
            try:
                board._member_event(self.root, "branch_action_done", {"request_id": rid, "branch": branch, "host_id": self.host_id,
                                                                     "ok": result["ok"], "detail": short_text(result["detail"], 290)})
            except Exception as exc:  # noqa: BLE001 - the branch report says it too
                _swallowed("Host._branch_actions", exc, ref)
            self.out(f"host: {act.get('by') or 'a person'} asked to {act.get('action')} {branch}: {result['detail']}")
            done.append({"branch": branch, **result})
        if done:
            self._cleanup(view, force=True)  # the board's list of unmerged work changes now
        return done

    def _do_branch_action(self, branch: str, ref: str | None, act: dict) -> dict:
        if not self._unmerged_here(branch):
            return {"ok": False, "detail": f"{branch} is not a branch with unmerged work on this host any more"}
        try:
            base = work.base_branch(self.root)
            here = work.current_branch(self.root)
        except work.WorkError as exc:
            return {"ok": False, "detail": str(exc)[:200]}
        if branch == here:
            return {"ok": False, "detail": f"{branch} is checked out in this host's working copy"}
        remote = bool(config.remote(self.root)) and bool(work._git(self.root, "remote", check=False))
        by = act.get("by") or "a person"
        if act.get("action") == "merge":
            slug = branch.removeprefix("coven/")
            merged = merge_into_base(self.root, branch, base, f"merge-{slug}", f"Merge {branch}{f' ({ref})' if ref else ''}; merged by {by}'s request",
                                     f"merge-check-{slug}.log")
            if not merged["ok"]:
                return {"ok": False, "detail": merged["why"]}
            for path in _worktrees(self.root).get(branch, []):
                remove_worktree(self.root, path)
            drop_branch(self.root, branch, remote)
            if ref:
                try:
                    board.task_merged(self.root, ref, branch, merged["commit"], base, [], "person", by)
                except Exception as exc:  # noqa: BLE001
                    _swallowed("Host._do_branch_action", exc, ref)
                work._release_quietly(self.root, ref, "merged")
                _forget(self.root, ref)
                forget_sessions(self.root, ref)
            return {"ok": True, "detail": f"merged into {base} at {merged['commit'][:7]}{' and pushed' if merged['pushed'] else ''}; the branch is deleted"}
        archive = config.coven_dir(self.root) / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        tip = work._git(self.root, "rev-parse", "--short", branch, check=False).strip()
        bundle = archive / f"{branch.removeprefix('coven/')}-{tip}.bundle"
        made = subprocess.run(["git", "bundle", "create", str(bundle), branch], cwd=self.root, capture_output=True, text=True, check=False)
        if made.returncode != 0:
            return {"ok": False, "detail": f"could not keep a bundle of {branch}: {short_text(made.stderr, 160)}"}
        for path in _worktrees(self.root).get(branch, []):
            remove_worktree(self.root, path)
        drop_branch(self.root, branch, remote)
        if ref:
            work._release_quietly(self.root, ref, "discarded")
            _forget(self.root, ref)
        return {"ok": True, "detail": f"discarded; a copy is kept on {board.member(self.root)} in .coven/archive/{bundle.name}"}

    def _unmerged_here(self, branch: str) -> bool:
        """Whether `branch` is a local coven/ branch with commits not in the base."""
        if not branch.startswith("coven/") or not work._git(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
            return False
        try:
            base = work.base_branch(self.root)
        except work.WorkError:
            return False
        return bool(work._git(self.root, "rev-list", "--count", f"{base}..{branch}", check=False) not in ("", "0"))

    def _cleanup(self, view: dict, force: bool = False) -> dict | None:
        """Every PRUNE_EVERY seconds: prune (when this host prunes) and report the unmerged work of finished tasks. Never raises."""
        now = self.clock()
        if not force and self._pruned_at is not None and now - self._pruned_at < PRUNE_EVERY:
            return None
        self._pruned_at = now
        try:
            result = prune_branches(self.root, view, set(self.running), dry_run=not self.prune)
        except Exception as exc:  # noqa: BLE001 - cleanup is housekeeping; the work goes on
            self.out(f"host: branch cleanup skipped ({str(exc)[:160]})")
            return None
        if self.prune and (result["deleted"] or result["worktrees"]):
            self.out(f"host: cleanup: deleted {len(result['deleted'])} merged branch(es), {result['worktrees']} worktree(s); "
                     f"{len(result['unmerged'])} with unmerged work wait for Merge and clean")
        unmerged = result["unmerged"][:30]
        if unmerged != self._reported:
            try:
                board.branch_report(self.root, unmerged)
                self._reported = unmerged
            except Exception as exc:  # noqa: BLE001 - the next cleanup reports again
                _swallowed("Host._cleanup", exc, None)
        return result

    def _accept_progress(self, ref: str, request_id: str | None, state: str, reason: str | None = None) -> None:
        """Tell the board how an Accept stands. A courtesy: the merge never waits on it."""
        try:
            board.accept_progress(self.root, ref, request_id or "", state, reason)
        except Exception as exc:  # noqa: BLE001
            _swallowed("Host._accept_progress", exc, ref)
