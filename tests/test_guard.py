import copy

import pytest

from coven.guard import decide


def req(tool, **inp):
    return {"tool_name": tool, "tool_input": inp}


@pytest.mark.parametrize("p", [".env", "a/.env.local", ".dev.vars", ".coven/x.json",
                               "sub/credentials", "keys/id.pem"])
def test_denies_secret_read(tmp_path, p):
    r = decide(req("fs_read", path=p), tmp_path)
    assert r and r["decision"] == "deny"


def test_denies_secret_in_command(tmp_path):
    assert decide(req("execute_bash", command="cat .env"), tmp_path)["decision"] == "deny"


def test_denies_write_outside_root(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    assert decide(req("fs_write", path="../x.py"), root)["decision"] == "deny"
    assert decide(req("fs_write", path="/etc/passwd"), root)["decision"] == "deny"


def test_denies_symlink_escape(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    (root / "l").symlink_to(tmp_path)
    assert decide(req("fs_write", path="l/x"), root)["decision"] == "deny"


def test_no_opinion_otherwise(tmp_path):
    assert decide(req("fs_write", path="src/a.py"), tmp_path) is None
    assert decide(req("fs_read", path="/etc/hostname"), tmp_path) is None
    assert decide(req("execute_bash", command="ls"), tmp_path) is None
    assert decide("junk", tmp_path) is None
    assert decide({}, tmp_path) is None


def test_never_mutates_input(tmp_path):
    p = req("fs_write", path="../x", paths=["a"])
    before = copy.deepcopy(p)
    decide(p, tmp_path)
    assert p == before


def test_worktree_under_dot_coven_allowed(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    assert decide(req("fs_read", path="src/a.py"), wt) is None
    assert decide(req("fs_write", path=str(wt / "src" / "a.py")), wt) is None


def test_worktree_secret_still_denied(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    r = decide(req("fs_read", path=str(wt / ".env")), wt)
    assert r and r["decision"] == "deny"


def test_traversal_into_tokens_denied(tmp_path):
    (tmp_path / ".coven").mkdir()
    (tmp_path / "sub").mkdir()
    r = decide(req("fs_read", path="sub/../.coven/tokens"), tmp_path)
    assert r and r["decision"] == "deny"


def test_traversal_from_worktree_denied(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    (tmp_path / ".env").write_text("x")
    r = decide(req("fs_read", path="../../../.env"), wt)
    assert r and r["decision"] == "deny"


def test_symlink_to_secret_denied(tmp_path):
    (tmp_path / ".coven").mkdir()
    (tmp_path / ".coven" / "tokens").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / ".coven" / "tokens")
    r = decide(req("fs_read", path="link"), tmp_path)
    assert r and r["decision"] == "deny"


def test_command_with_absolute_worktree_path_allowed(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    assert decide(req("execute_bash", command=f"ls {wt}/src"), wt) is None


def test_cd_into_worktree_root_allowed(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    assert decide(req("execute_bash", command=f"cd {wt} && ls"), wt) is None
    assert decide(req("execute_bash", command=f"cd {wt}/src; ls"), wt) is None
    assert decide(req("execute_bash", command="cd . && ls"), wt) is None


def test_worktree_root_path_itself_allowed(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    assert decide(req("fs_read", path=str(wt)), wt) is None


def test_worktree_secret_in_command_denied(tmp_path):
    wt = tmp_path / ".coven" / "worktrees" / "t1"
    wt.mkdir(parents=True)
    r = decide(req("execute_bash", command=f"cat {wt}/.env"), wt)
    assert r and r["decision"] == "deny"


def test_only_denies_never_rewrites():
    from coven import guard

    assert "updatedInput" in guard.__doc__
    assert "rm -rf" in guard.__doc__


def test_declared_paths_parsing(monkeypatch):
    from coven.guard import declared_paths
    monkeypatch.delenv("COVEN_PATHS", raising=False)
    assert declared_paths() == []
    monkeypatch.setenv("COVEN_PATHS", "not json")
    assert declared_paths() == []
    monkeypatch.setenv("COVEN_PATHS", '{"a": 1}')
    assert declared_paths() == []
    monkeypatch.setenv("COVEN_PATHS", '["src/a.py", 3]')
    assert declared_paths() == ["src/a.py", "3"]


def test_gate_denies_write_outside_declared_paths(monkeypatch, tmp_path):
    import io
    import json

    from coven import gate
    monkeypatch.setenv("COVEN_GATE", "1")
    monkeypatch.setenv("COVEN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COVEN_PATHS", json.dumps(["src/ok.py"]))
    monkeypatch.setattr(gate.emit, "deliver", lambda e, root=None: "log")

    def call(path):
        payload = {"tool_name": "fs_write", "tool_input": {"path": path}, "cwd": str(tmp_path)}
        err = io.StringIO()
        return gate.run(io.StringIO(json.dumps(payload)), err), err.getvalue()

    code, err = call("src/other.py")
    assert code == 2 and err
    assert call("src/ok.py")[0] == 0
