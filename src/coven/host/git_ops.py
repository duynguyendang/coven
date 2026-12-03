"""Git for the host: worktrees (and the dependencies linked into them), carrying a working copy's changes, pruning `coven/` branches,
and the merge itself (`merge_into_base`: merge, project check, push of the base)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .. import config, redact, specmap, work
from .common import HostError, _forget, _slug, load, worktree_dir


# Installed dependencies are not in git, so a fresh worktree lacks them and the project's tests cannot run there.
# The host links them from the main checkout (never copies) and tells git to ignore the links: they are the host's,
# not the task's change, and never count against `_Paths:_`.
DEPENDENCY_DIRS = ("server/node_modules", "server/worker/node_modules")  # this repository's own layout


COMMON_DEPENDENCY_DIRS = ("node_modules", ".venv", "venv", "vendor/bundle")


def dependency_dirs(root: Path) -> list[str]:
    """The installed-dependency folders a worktree links, relative to the root.

    `dependency_dirs` in the repo's `.coven/config.json` is used as written. Without it, the folders that exist untracked
    in the main checkout: the common ones at the root (`node_modules`, `.venv`, ...) and `<folder>/node_modules` one level down."""
    named = config.repo_setting(root, "dependency_dirs")
    if isinstance(named, list):
        return [d.strip("/") for d in named if isinstance(d, str) and d.strip("/") and ".." not in Path(d).parts and not Path(d).is_absolute()]
    found = list(DEPENDENCY_DIRS) + list(COMMON_DEPENDENCY_DIRS)
    try:
        found += [f"{child.name}/node_modules" for child in sorted(root.iterdir()) if child.is_dir() and not child.name.startswith(".") and child.name != "node_modules"]
    except OSError:
        pass
    out = []
    for rel in dict.fromkeys(found):
        source = root / rel
        if source.is_dir() and not source.is_symlink() and not work._git(root, "ls-files", "--", rel, check=False):
            out.append(rel)
    return out


def link_dependencies(root: Path, path: Path) -> list[str]:
    """Link the main checkout's installed dependencies into a worktree. Returns the links made or kept."""
    wanted = dependency_dirs(root)
    common = Path(work._git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False) or root / ".git")
    exclude = common / "info" / "exclude"
    names = sorted({Path(rel).name for rel in wanted})
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        known = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        missing = [n for n in names if f"\n{n}\n" not in f"\n{known}"]
        if missing:
            exclude.write_text(known + ("" if known.endswith("\n") or not known else "\n")
                               + "# coven: dependency links in host worktrees (a symlink is not matched by `name/`)\n" + "\n".join(missing) + "\n", encoding="utf-8")
    except OSError:
        pass
    linked = []
    for rel in wanted:
        source, target = root / rel, path / rel
        if not source.is_dir() or not target.parent.is_dir():
            continue
        if not target.exists() and not target.is_symlink():
            try:
                target.symlink_to(source, target_is_directory=True)
            except OSError:
                continue
        linked.append(rel)
    return linked


def task_changes(root: Path, path: Path, task: dict) -> list[str]:
    """The task's change in its worktree: what git sees, without the host's dependency links, and with what Kiro
    rewrites by itself put back (it upgrades `.kiro/agents/*.json` when it runs; that is not the task's work)."""
    files = sorted(work.dirty(path))
    out = []
    links = dependency_dirs(root)
    for f in files:
        if f in links or any(f.startswith(d + "/") for d in links):
            continue
        if f.startswith(".kiro/agents/") and not specmap.covers(task, f):
            if work._git(path, "ls-files", "--", f, check=False):
                work._git(path, "checkout", "--", f, check=False)
            else:
                try:
                    (path / f).unlink()
                except OSError:
                    pass
            continue
        out.append(f)
    return out


def prepare_worktree(root: Path, task: dict, base: str, detached: bool = False, suffix: str = "") -> tuple[Path, str | None]:
    """A checkout of `base` for one agent: on the task's branch (build) or detached (inspect), with dependencies linked."""
    path = worktree_dir(root, _slug(task) + suffix)
    branch = None if detached else work.branch_for(task)
    if path.exists():
        link_dependencies(root, path)
        return path, branch
    path.parent.mkdir(parents=True, exist_ok=True)
    if detached:
        work._git(root, "worktree", "add", "--detach", str(path), base)
    elif work._git(root, "branch", "--list", branch):
        work._git(root, "worktree", "add", str(path), branch)  # a rework or a retry: the branch already holds earlier commits
    else:
        work._git(root, "worktree", "add", "-b", branch, str(path), base)
    link_dependencies(root, path)
    return path, branch


MAX_CARRY_BYTES = 2_000_000


def carry_changes(root: Path, path: Path) -> list[str]:
    """Bring the working copy's uncommitted changes into a throw-away checkout of its HEAD, so a reviewer sees what people see.

    Tracked changes come as a binary diff; new files that git does not ignore are copied. Returns the paths that differ from HEAD.
    """
    diff = subprocess.run(["git", "diff", "HEAD", "--binary"], cwd=root, capture_output=True, check=False).stdout
    if diff:
        applied = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=path, input=diff, capture_output=True, check=False)
        if applied.returncode != 0:
            raise HostError(f"could not bring the uncommitted changes into the checkout: {applied.stderr.decode(errors='replace').strip()[:200]}")
    listed = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=root, capture_output=True, check=False).stdout
    for name in filter(None, listed.decode(errors="replace").split("\0")):
        source, target = root / name, path / name
        if source.is_file() and not source.is_symlink() and source.stat().st_size <= MAX_CARRY_BYTES:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return sorted(work.dirty(path))


def remove_worktree(root: Path, path: str | Path | None) -> None:
    if path and Path(path).exists():
        work._git(root, "worktree", "remove", "--force", str(path), check=False)


# ------------------------------------------------------------------------ one run


def stop_leftover_runs(root: Path) -> int:
    """At start: stop the kiro-cli runs an earlier host process of this working copy left behind (it was killed, its runs
    went on, unwatched, and would race the runs this process starts). Matched by the COVEN_ROOT the host gave the run.
    Linux /proc only; elsewhere it finds nothing. Never raises."""
    import signal
    mine = str(Path(root).resolve())
    stopped = 0
    try:
        pids = [int(x) for x in os.listdir("/proc") if x.isdigit()]
    except OSError:
        return 0
    for pid in pids:
        if pid == os.getpid():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if not any(arg.endswith(b"kiro-cli") for arg in cmd[:2]) or b"--no-interactive" not in cmd:  # a binary, or a script
                continue
            env = dict(kv.split(b"=", 1) for kv in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if b"=" in kv)
            if env.get(b"COVEN_ROOT", b"").decode(errors="replace") and str(Path(env[b"COVEN_ROOT"].decode()).resolve()) == mine:
                os.kill(pid, signal.SIGTERM)
                stopped += 1
        except (OSError, ValueError):
            continue
    return stopped


def _origin_tip(root: Path, branch: str) -> str | None:
    """The commit `branch` points at on origin now, or None when it is not there."""
    found = work.git_run(root, "ls-remote", "--heads", config.remote(root), branch, timeout=work.GIT_NETWORK_TIMEOUT)
    line = (found.stdout or "").strip().splitlines()
    return line[0].split()[0] if found.returncode == 0 and line else None


MERGE_CHECK = "make verify"


def merge_check(root: Path | None = None) -> str | None:
    """The check a merge must pass: `COVEN_MERGE_CHECK`, else `merge_check` in the repo's `.coven/config.json`, else `make verify`
    when the repo has that target. None when the repo has no check: the host then refuses to merge (it never guesses a command)."""
    configured = config.merge_check(root)
    if configured:
        return configured
    if root is None:
        return MERGE_CHECK
    try:
        if re.search(r"^verify\s*:", (Path(root) / "Makefile").read_text(encoding="utf-8", errors="replace"), re.M):
            return MERGE_CHECK
    except OSError:
        pass
    return None


def drop_branch(root: Path, branch: str, remote: bool) -> None:
    """Delete a merged coven/ branch here and, when it is there, on origin."""
    work._git(root, "branch", "-D", branch, check=False)
    if remote and work.git_run(root, "ls-remote", "--exit-code", "--heads", config.remote(root), branch, timeout=work.GIT_NETWORK_TIMEOUT).returncode == 0:
        work.git_run(root, "push", config.remote(root), "--delete", branch, timeout=work.GIT_NETWORK_TIMEOUT)


# ------------------------------------------------------------------ branch cleanup (no host is visited by hand)

PRUNE_EVERY = 600  # seconds between cleanups on a host that prunes


MAX_TAKEOVERS = 2  # a task whose host went silent this often is not taken over again: it waits for a person


SCRATCH_KEEP = 2 * 3600  # a throw-away checkout younger than this is never removed (a run lasts at most RUN_TIMEOUT)


CLOSED = ("done", "merged", "replaced", "abandoned")


# A local record in one of these states still needs its branch: a run, a review, a question, a retry.
IN_USE = ("running", "submitted", "answered", "needs_clarification", "needs_split", "held", "failed")


def prunes_branches() -> bool:
    """Whether this host deletes its finished coven/ branches by itself (`--prune-branches`, `COVEN_PRUNE_BRANCHES=1`)."""
    return os.environ.get("COVEN_PRUNE_BRANCHES") == "1"


def _branch_tasks(root: Path, view: dict) -> dict[str, str]:
    """branch -> task ref, from the specs here, the board's council tasks and this host's records."""
    out = {work.branch_for(t): ref for ref, t in specmap.load(root).items()}
    for sp in view.get("specs") or []:
        for t in sp.get("tasks") or []:
            out.setdefault(t.get("branch") or work.branch_for({"spec": sp.get("spec"), "task_id": t.get("task_id")}), f"{sp.get('spec')}#{t.get('task_id')}")
    for ref, record in load(root).items():
        if record.get("branch"):
            out[record["branch"]] = ref
    return out


def _closed_on_board(task: dict | None) -> bool:
    t = task or {}
    return t.get("status") == "completed" or t.get("doer_state") in CLOSED or bool(t.get("merged"))


def prune_branches(root: Path, view: dict, running: set[str] | frozenset = frozenset(), dry_run: bool = False) -> dict:
    """Delete this host's coven/ branches whose task is finished and whose commits are all in the base, here and on origin,
    with their worktrees; list the finished tasks' branches that still hold unmerged commits (a person merges them from the
    web: Merge and clean). Never touches the checked-out branch, a running task's, or a branch a local record still uses.
    Never force-pushes; never deletes a commit that is not in the base."""
    out: dict = {"deleted": [], "unmerged": [], "kept": [], "worktrees": 0}
    try:
        base = work.base_branch(root)
        here = work.current_branch(root)
    except work.WorkError as exc:
        out["error"] = str(exc)[:200]
        return out
    refs = _branch_tasks(root, view)
    tasks = {f"{sp.get('spec')}#{t.get('task_id')}": t for sp in view.get("specs") or [] for t in sp.get("tasks") or []}
    records = load(root)
    trees = _worktrees(root)
    remote = bool(config.remote(root)) and bool(work._git(root, "remote", check=False))
    for branch in work._git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/coven/", check=False).splitlines():
        branch = branch.strip()
        if not branch or branch == here:
            continue
        ref = refs.get(branch)
        record = records.get(ref) if ref else None
        if ref and ref in running:
            out["kept"].append(branch)
            continue
        ahead = int(work._git(root, "rev-list", "--count", f"{base}..{branch}", check=False) or 0)
        open_task = ref and not _closed_on_board(tasks.get(ref)) and not branch.startswith("coven/prepare-")
        if open_task or (record and record.get("state") in IN_USE and not _closed_on_board(tasks.get(ref))):
            # An open task keeps its branch while it holds something: a commit, an uncommitted change, or a submitted or
            # answered run. An idle open task's empty, clean branch holds nothing: it goes (a retry makes a fresh one).
            busy_state = record and record.get("state") in ("running", "submitted", "answered")
            if ahead and not busy_state and (tasks.get(ref) or {}).get("doer_state") not in ("submitted", "working", "answered"):
                # an idle open task (failed, held, a question) whose branch holds work: listed, so a person can merge or
                # discard it from the board without visiting this host; it is kept until then
                tip = work._git(root, "rev-parse", branch, check=False)
                out["unmerged"].append({"branch": branch, "task": ref, "ahead": ahead, "open": True,
                                        **({"tip": tip} if re.fullmatch(r"[0-9a-f]{40}", tip or "") else {})})
            if ahead or busy_state or any(work._git(root, "-C", p, "status", "--porcelain", check=False).strip() for p in trees.get(branch, [])):
                out["kept"].append(branch)
                continue
            if not dry_run:
                for path in trees.get(branch, []):
                    remove_worktree(root, path)
                drop_branch(root, branch, remote)  # all of it is in the base: nothing is lost here or on origin
            out["deleted"].append(branch)
            continue
        if ahead:
            tip = work._git(root, "rev-parse", branch, check=False)
            out["unmerged"].append({"branch": branch, "task": ref, "ahead": ahead, **({"tip": tip} if re.fullmatch(r"[0-9a-f]{40}", tip or "") else {})})
            continue
        if not dry_run:
            for path in trees.get(branch, []):
                remove_worktree(root, path)
            drop_branch(root, branch, remote)
            if ref and record:
                _forget(root, ref)
        out["deleted"].append(branch)
    # Throw-away checkouts (merge, review) and worktrees of branches that are gone: nothing runs in them. A review job's
    # checkout is in no record: it is kept while its job runs (its name starts with the job's slug) and for SCRATCH_KEEP
    # seconds after it was made, so a reviewer's checkout never disappears under her.
    live = {str(Path(r["worktree"]).resolve()) for ref, r in records.items() if r.get("worktree") and (ref in running or r.get("state") in IN_USE)}
    busy = {_slug({"spec": r.partition("#")[0], "task_id": r.partition("#")[2][:16]}) for r in running if "#" in r}
    for path, branch in _worktree_paths(root):
        name = Path(path).name
        if any(name == b or name.startswith(b + "--") for b in busy):
            continue
        try:
            if time.time() - Path(path).stat().st_mtime < SCRATCH_KEEP:
                continue
        except OSError:
            pass
        if path in live or (branch and branch in out["kept"]) or (branch and branch in [u["branch"] for u in out["unmerged"]]):
            continue
        if not dry_run:
            remove_worktree(root, path)
        out["worktrees"] += 1
    if remote and not dry_run:
        out["deleted"] += _prune_origin(root, base, set(out["kept"]) | {u["branch"] for u in out["unmerged"]})
    if not dry_run:
        work._git(root, "worktree", "prune", check=False)
    return out


def _prune_origin(root: Path, base: str, keep: set[str]) -> list[str]:
    """coven/ branches only origin still has (their host deleted its own copy, or is gone) whose tip is already in the
    base: deleted on origin. A tip this clone does not have, or one not in the base, is left alone."""
    gone = []
    listing = work.git_run(root, "ls-remote", "--heads", config.remote(root), "refs/heads/coven/*", timeout=work.GIT_NETWORK_TIMEOUT)
    for line in (listing.stdout or "").splitlines():
        sha, _, name = line.partition("\t")
        branch = name.removeprefix("refs/heads/")
        if not branch.startswith("coven/") or branch in keep or work._git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
            continue
        if subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=root, capture_output=True, check=False).returncode != 0:
            continue  # not here: cannot tell whether it is in the base
        if subprocess.run(["git", "merge-base", "--is-ancestor", sha, base], cwd=root, capture_output=True, check=False).returncode != 0:
            continue
        drop_branch(root, branch, True)  # the one place that deletes on origin (it checks the branch is there first)
        gone.append(f"{config.remote(root)}/{branch}")
    return gone


def _worktree_paths(root: Path) -> list[tuple[str, str | None]]:
    """(path, branch or None) of every worktree under .coven/worktrees."""
    inside = str((Path(root) / ".coven" / "worktrees").resolve())
    found, path = [], None
    for line in work._git(root, "worktree", "list", "--porcelain", check=False).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
            if path.startswith(inside):
                found.append([path, None])
        elif line.startswith("branch ") and found and found[-1][0] == path:
            found[-1][1] = line[len("branch "):].strip().removeprefix("refs/heads/")
    return [(p, b) for p, b in found]


def _worktrees(root: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path, branch in _worktree_paths(root):
        if branch:
            out.setdefault(branch, []).append(path)
    return out


_FAILURE_LINE = re.compile(r"^\s*(FAILED |not ok |E\s{2,}\S|Error:|error:|AssertionError|.*\berror TS\d+)")


def check_failures(log: Path, limit: int = 6) -> list[str]:
    """The first failing lines of a project check's log (pytest FAILED/E lines, node:test `not ok`, tsc errors), short and
    redacted: what the Dev needs to fix a branch that broke the merged tree. Empty when the log says nothing recognisable."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    found: list[str] = []
    for line in lines:
        if _FAILURE_LINE.match(line) and "# coven cloud: unhandled error" not in line:
            text = redact.redact_text(" ".join(line.split()))[:160]
            if text not in found:
                found.append(text)
        if len(found) >= limit:
            break
    return found


def merge_into_base(root: Path, branch: str, base: str, checkout: str, message: str, log_name: str) -> dict:
    """The merge itself, for a task or a prep branch: `--no-ff` in a throw-away checkout of the base (origin's when there is
    one), the project check (`COVEN_MERGE_CHECK`) on the merged tree, a push of the base (never forced), and the working copy
    follows when it is on the base and clean. {"ok": True, commit, pushed, local} or {"ok": False, why}; nothing half-done."""
    check_command = merge_check(root)
    if check_command and config.merge_check_untrusted(root):
        return {"ok": False, "why": "the merge check comes from .coven/config.json, which git tracks: anyone who can push to this repository could change the command this host runs. "
                                    "Set COVEN_MERGE_CHECK in this host's environment to the command you trust (or keep .coven/config.json out of git), then retry"}
    if not check_command:
        return {"ok": False, "why": "this repository has no merge check: set `merge_check` in .coven/config.json (or COVEN_MERGE_CHECK) to the command that tests it, then retry"}
    remote = config.remote(root) in work._git(root, "remote", check=False).split()
    if remote:
        fetched = work.git_run(root, "fetch", config.remote(root), base, timeout=work.GIT_NETWORK_TIMEOUT)
        start = "FETCH_HEAD" if fetched.returncode == 0 else base
    else:
        start = base
    path = worktree_dir(root, checkout)
    if path.exists():
        remove_worktree(root, path)
    work._git(root, "worktree", "add", "--detach", str(path), work._git(root, "rev-parse", start))
    try:
        merged = subprocess.run(["git", "merge", "--no-ff", "--no-edit", "-m", message, branch], cwd=path, capture_output=True, text=True, check=False)
        if merged.returncode != 0:
            subprocess.run(["git", "merge", "--abort"], cwd=path, capture_output=True, check=False)
            return {"ok": False, "kind": "conflict", "why": f"{branch} does not merge cleanly into {base}"}
        link_dependencies(root, path)  # the check needs the installed tools (tsc), which a fresh worktree lacks
        log = config.coven_dir(root) / "data" / log_name
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
            check = subprocess.run(check_command, shell=True, cwd=path, capture_output=True, text=True, timeout=1800, check=False)
            log.write_text((check.stdout or "")[-200_000:] + (check.stderr or "")[-50_000:], encoding="utf-8")
            passed = check.returncode == 0
        except subprocess.TimeoutExpired:
            passed = False
        if not passed:
            return {"ok": False, "kind": "check_failed", "why": f"`{check_command}` failed on the merged tree; see {log.name}",
                    "failures": check_failures(log)}
        sha = work._git(path, "rev-parse", "HEAD")
        if remote:
            pushed = work.git_run(root, "push", config.remote(root), f"{sha}:refs/heads/{base}", timeout=work.GIT_NETWORK_TIMEOUT)
            if pushed.returncode != 0:
                return {"ok": False, "why": f"pushing {base} failed: {(pushed.stderr or pushed.stdout).strip()[:160]}"}
        # The working copy follows only when it is on the base and clean; otherwise the person pulls.
        local = "updated"
        if work.current_branch(root) == base and not work.dirty(root):
            if subprocess.run(["git", "merge", "--ff-only", sha], cwd=root, capture_output=True, check=False).returncode != 0:
                local = "not updated (run git pull)"
        elif work.current_branch(root) != base:
            work._git(root, "update-ref", f"refs/heads/{base}", sha, check=False)
        else:
            local = "not updated: it has uncommitted changes (run git pull)"
    finally:
        remove_worktree(root, path)
    return {"ok": True, "commit": sha, "pushed": remote, "local": local}


def _drop_unused_branch(root: Path, record: dict) -> None:
    """A failed build that never committed: drop its branch too, so the next try starts from today's base
    (with the plan steps merged since), not from the base of the failed run."""
    branch = record.get("branch")
    if branch and branch.startswith("coven/") and not record.get("commits"):
        work._git(root, "branch", "-D", branch, check=False)
