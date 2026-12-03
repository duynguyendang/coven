import json
import time

from coven import config, sessions


def _file(root):
    return config.state_dir(root) / sessions.SESSIONS_FILE


def test_chat_key_stores_nothing(tmp_path):
    sessions.remember_session(tmp_path, "chat#1", "grey-witch", "abc")
    assert not _file(tmp_path).exists()
    assert sessions.session_for(tmp_path, "chat#1", "grey-witch") is None


def test_task_and_thread_keys_resume_and_forget(tmp_path):
    sessions.remember_session(tmp_path, "spec#1", "green-witch", "s1")
    sessions.remember_session(tmp_path, "thread#t1", "grey-witch", "s2")
    assert sessions.session_for(tmp_path, "spec#1", "green-witch") == "s1"
    assert sessions.session_for(tmp_path, "thread#t1", "grey-witch") == "s2"
    sessions.forget_sessions(tmp_path, "spec#1")
    assert sessions.session_for(tmp_path, "spec#1", "green-witch") is None
    assert sessions.session_for(tmp_path, "thread#t1", "grey-witch") == "s2"


def test_thread_entries_expire_after_two_days_tasks_after_seven(tmp_path):
    old = time.time() - 3 * 86400
    config.state_dir(tmp_path).mkdir(parents=True, exist_ok=True)
    _file(tmp_path).write_text(json.dumps({
        "thread#a|grey-witch": {"id": "t", "at": old},
        "spec#1|green-witch": {"id": "k", "at": old},
    }))
    assert sessions.session_for(tmp_path, "thread#a", "grey-witch") is None
    assert sessions.session_for(tmp_path, "spec#1", "green-witch") == "k"


def test_thread_entries_capped_at_twenty(tmp_path):
    for i in range(25):
        sessions.remember_session(tmp_path, f"thread#{i}", "grey-witch", f"s{i}")
    data = json.loads(_file(tmp_path).read_text())
    assert len(data) == sessions.THREAD_MAX == 20
    assert "thread#24|grey-witch" in data and "thread#0|grey-witch" not in data


def test_runner_reexports():
    from coven.host import runner
    assert runner.session_for is sessions.session_for and runner.remember_session is sessions.remember_session
    assert runner.forget_sessions is sessions.forget_sessions
