import itertools

import pytest

from coven.stuck_audit import CLASSES, classify_stuck as c


def test_needs_work():
    assert c("claimed", True, False, False, True) == "needs-work"


def test_branch_not_local_is_unknown_never_needs_work():
    assert c("claimed", False, False, False, True) == "unknown"
    assert c("claimed", None, False, False, True) == "unknown"


def test_done_merged():
    assert c("claimed", True, True, False, True) == "done-merged"


def test_superseded():
    assert c("claimed", True, False, True, True) == "superseded"


def test_obsolete():
    assert c("claimed", True, False, False, False) == "obsolete"


def test_offline_host_alone_never_cancels():
    assert c("offline") == "unknown"
    assert c("offline", None, None, None, None) == "unknown"


def test_missing_evidence_is_unknown():
    assert c("claimed", True, None, False, True) == "unknown"
    assert c("claimed", True, False, None, True) == "unknown"
    assert c("claimed", True, False, False, None) == "unknown"


@pytest.mark.parametrize("a", list(itertools.product((True, False, None), repeat=4)))
def test_always_a_known_class(a):
    assert c("x", *a) in CLASSES
    if a[0] is not True:
        assert c("x", *a) != "needs-work"


# ---- the read-only audit

import subprocess
from pathlib import Path

from coven import stuck_audit


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _task(tid, **kw):
    return {"task_id": tid, "doer_state": "working", **kw}


def test_audit_classes_with_evidence(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("COVEN_BASE_BRANCH", "main")
    _git(root, "checkout", "-qb", "coven/council-r1")
    (root / "m.txt").write_text("m")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "work")
    _git(root, "checkout", "-q", "main")
    _git(root, "merge", "-q", "--no-ff", "-m", "Merge coven/council-r1 (council#r1): ok", "coven/council-r1")
    _git(root, "checkout", "-qb", "coven/council-r2")
    (root / "b.txt").write_text("b")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "work")
    _git(root, "checkout", "-q", "main")
    view = {"specs": [{"spec": "council", "tasks": [
        _task("r1"), _task("r2"), _task("r3", branch_host="other-host"), {"task_id": "r4", "doer_state": "done"}]}]}
    rows = {r["task"]: r for r in stuck_audit.audit(root, view, "me")}
    assert set(rows) == {"council#r1", "council#r2", "council#r3"}
    assert rows["council#r1"]["class"] == "done-merged" and rows["council#r1"]["commit"] and rows["council#r1"]["merge"]
    assert rows["council#r2"]["branch"] == "coven/council-r2" and rows["council#r2"]["class"] == "unknown"
    assert rows["council#r3"]["class"] == "unknown" and "other-host" in rows["council#r3"]["next"]
    assert "council#r1  done-merged" in stuck_audit.render(list(rows.values()))


def test_audit_superseded_by_merged_task_on_same_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("COVEN_BASE_BRANCH", "main")
    root = _repo(tmp_path)
    _git(root, "checkout", "-qb", "coven/council-r2")
    (root / "c.txt").write_text("c")
    _git(root, "add", ".")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2024-01-01T00:00:00Z")  # the branch tip is old
    _git(root, "commit", "-qm", "work")
    _git(root, "checkout", "-q", "main")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2024-06-01T00:00:00Z")  # the merged task's commit is newer
    (root / "d.txt").write_text("d")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "later task")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    view = {"specs": [{"spec": "council", "tasks": [
        _task("r2", paths=["src/x.py"]),
        {"task_id": "r1", "doer_state": "done", "paths": ["src/"], "merged": {"commit": head}}]}]}
    (row,) = stuck_audit.audit(root, view, "me")
    assert row["class"] == "superseded" and row["later_merged"] == {"task": "council#r1", "commit": head}
    # an older merged commit than the branch tip is not "later": no supersede
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2023-01-01T00:00:00Z")
    (root / "e.txt").write_text("e")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "older")
    old = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    view["specs"][0]["tasks"][1]["merged"]["commit"] = old
    (row,) = stuck_audit.audit(root, view, "me")
    assert row["class"] != "superseded"


def test_audit_makes_no_board_write(tmp_path, monkeypatch):
    from coven import board

    root = _repo(tmp_path)
    monkeypatch.setattr(board, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("board call")))
    assert stuck_audit.audit(root, {"specs": [{"spec": "council", "tasks": [_task("r9")]}]}, "me")[0]["class"] == "unknown"


def test_branch_without_own_commits_is_not_merged(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("COVEN_BASE_BRANCH", "main")
    _git(root, "branch", "coven/council-r1")  # at the base tip, never worked
    (row,) = stuck_audit.audit(root, {"specs": [{"spec": "council", "tasks": [_task("r1")]}]}, "me")
    assert row["class"] == "unknown" and row["merge"] is None


def test_overlapping_but_narrower_merged_task_does_not_supersede(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("COVEN_BASE_BRANCH", "main")
    _git(root, "checkout", "-qb", "coven/council-r2")
    (root / "c.txt").write_text("c")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "work")
    _git(root, "checkout", "-q", "main")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    view = {"specs": [{"spec": "council", "tasks": [
        _task("r2", paths=["src/x.py", "src/y.py"]),
        {"task_id": "r1", "doer_state": "done", "paths": ["src/x.py"], "merged": {"commit": head}}]}]}
    (row,) = stuck_audit.audit(root, view, "me")
    assert row["class"] != "superseded"


def test_no_stuck_tasks():
    assert stuck_audit.render([]) == "no stuck tasks"
