from __future__ import annotations

import json

from coven import eventlog, events, relay, specmap


def wire(event: dict) -> bytes:
    return json.dumps(event).encode()


def sample(**overrides) -> dict:
    body = {
        "event_id": "evt_relay_1",
        "project_id": "coven",
        "run_id": "run_1",
        "type": "tool_call",
        "ts": events.now_iso(),
        "source": "kiro-hook",
        "payload": {"tool": "fs_write", "path": "/home/dev/a.py"},
    }
    body.update(overrides)
    return body


def test_handle_queues_an_event_and_replies_ok(root):
    reply = relay._handle(wire(sample()), root, {})

    assert reply == b"ok\n"
    assert eventlog.stats(root)["unsent"] == 1


def test_handle_rejects_bad_frames(root):
    assert relay._handle(b"not json", root, {}) == b"err json\n"
    assert relay._handle(b'{"event": {}}', root, {}) == b"err event\n"
    assert eventlog.stats(root)["total"] == 0


def test_handle_reports_a_full_disk_instead_of_crashing(root, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(eventlog, "append", boom)

    assert relay._handle(wire(sample()), root, {}) == b"err buffer\n"


def test_handle_drops_an_event_that_survives_redaction(root, monkeypatch):
    monkeypatch.setattr(relay, "redaction_failed", lambda _event: True)

    reply = relay._handle(wire(sample()), root, {})

    stored = [item.event for item in eventlog.pending(root)]
    assert reply == b"ok dropped\n"
    assert len(stored) == 1
    assert stored[0]["type"] == "warning"
    assert stored[0]["payload"]["reason"] == "redaction_failed"
    assert stored[0]["payload"]["dropped_event_id"] == "evt_relay_1"


def test_append_flags_a_write_outside_the_current_task(root):
    specs = specmap.load(root)

    started = events.make_event(
        project_id="coven", run_id="run_1", type="task_started", task_id="9"
    )
    on_path = events.make_event(
        project_id="coven",
        run_id="run_1",
        type="tool_call",
        task_id="9",
        payload={"tool": "fs_write", "path": "web/index.html"},
    )
    off_path = events.make_event(
        project_id="coven",
        run_id="run_1",
        type="tool_call",
        task_id="9",
        payload={"tool": "fs_write", "path": "src/other.py"},
    )

    for event in (started, on_path, off_path):
        relay._append(event, root, specs)

    kinds = [item.event["type"] for item in eventlog.pending(root)]
    assert kinds == ["task_started", "tool_call", "tool_call", "spec_deviation"]
    deviation = [item.event for item in eventlog.pending(root) if item.event["type"] == "spec_deviation"][0]
    assert deviation["payload"]["severity"] == "possible"
    assert deviation["payload"]["observed"] == "src/other.py"


def test_kiro_task_hooks_select_the_task_by_spec_and_number(root):
    """Two specs both have a task 9; the tasks file in Kiro's `spec_name` decides which one applies."""
    other = root / ".kiro" / "specs" / "other"
    other.mkdir()
    (other / "tasks.md").write_text("- [ ] 9. Something else\n  - _Paths: `other/`_\n")
    specs = specmap.load(root)
    relay._TASKS.clear()

    def hook(payload: dict) -> dict:
        (event,) = events.normalize_hook(payload, project_id="coven", run_id="run_k")
        return event

    started = hook({"hook_event_name": "PreTaskExec", "spec_name": f"{root}/.kiro/specs/other/tasks.md", "task_name": "9. Something else"})
    allowed = hook({"hook_event_name": "PostToolUse", "tool_name": "fs_write", "tool_input": {"path": f"{root}/other/x.py"}})
    off = hook({"hook_event_name": "PostToolUse", "tool_name": "fs_write", "tool_input": {"path": f"{root}/web/index.html"}})
    for event in (started, allowed, off):
        relay._append(event, root, specs)

    (deviation,) = [p.event for p in eventlog.pending(root) if p.event["type"] == "spec_deviation"]
    assert deviation["task_id"] == "9"
    assert deviation["payload"]["spec"] == "other"
    assert deviation["payload"]["expected"] == ["other/"]
    assert deviation["payload"]["observed"] == "web/index.html"  # allowed in demo#9, not in other#9


def test_an_ambiguous_task_without_a_spec_raises_nothing(root):
    other = root / ".kiro" / "specs" / "other"
    other.mkdir()
    (other / "tasks.md").write_text("- [ ] 9. Something else\n  - _Paths: `other/`_\n")
    specs = specmap.load(root)
    relay._TASKS.clear()

    relay._append(events.make_event(project_id="coven", run_id="run_a", type="task_started", task_id="9"), root, specs)
    relay._append(events.make_event(project_id="coven", run_id="run_a", type="tool_call",
                                    payload={"tool": "fs_write", "path": "src/x.py"}), root, specs)

    assert "spec_deviation" not in [p.event["type"] for p in eventlog.pending(root)]


def test_status_reports_a_stopped_relay(root):
    info = relay.status(root)

    assert info["relay"] == "stopped"
    assert info["project"] == "unlinked"
    assert info["cloud"] == "not configured"
    assert info["token"] == "missing"
    assert info["events"] == {"total": 0, "unsent": 0, "oldest_unsent": None}


# ------------------------------------------------------------- one pooled client, bounded caches


class _PooledHttpx:
    """A stand-in for the httpx module that records every Client and what each one sent."""

    class HTTPError(Exception):
        pass

    class Limits:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class Response:
        status_code = 200

        def json(self):
            return {}

    clients: list = []

    class Client:
        def __init__(self, **kwargs):
            self.kwargs, self.urls, self.closed = kwargs, [], False
            _PooledHttpx.clients.append(self)

        def post(self, url, **kwargs):
            self.urls.append(url)
            return _PooledHttpx.Response()

        def close(self):
            self.closed = True

    @staticmethod
    def post(url, **kwargs):  # the module-level call a pump must not use
        raise AssertionError(f"httpx.post({url}) opens a connection of its own")


def test_the_pump_shares_one_client_between_pushes_and_heartbeats(root, monkeypatch):
    import sys
    import threading

    _PooledHttpx.clients = []
    monkeypatch.setitem(sys.modules, "httpx", _PooledHttpx)
    eventlog.append(events.make_event(project_id="coven", run_id="run_a", type="tool_call"), root)
    stopping = threading.Event()
    pushed = threading.Event()
    original = relay._push

    def push_then_stop(*args, **kwargs):
        sent = original(*args, **kwargs)
        if sent:
            eventlog.append(events.make_event(project_id="coven", run_id="run_a", type="tool_call"), root)  # a second batch
            if len(_PooledHttpx.clients[0].urls) >= 3:
                pushed.set()
                stopping.set()
        return sent

    monkeypatch.setattr(relay, "_push", push_then_stop)
    errors = []
    thread = threading.Thread(target=relay._pump, args=(stopping, lambda: [(root, "http://cloud", "tok")], lambda r, m: errors.append(m)))
    thread.start()
    thread.join(timeout=20)
    assert not thread.is_alive() and not errors, errors
    (client,) = _PooledHttpx.clients
    assert client.kwargs["timeout"] == 10.0
    assert client.kwargs["limits"].kwargs == {"max_keepalive_connections": 10, "max_connections": 20}
    assert client.closed, "closed when the pump stops"
    assert any(u.endswith("/v1/events") for u in client.urls) and any(u.endswith("/v1/heartbeat") for u in client.urls)
    assert len([u for u in client.urls if u.endswith("/v1/events")]) >= 2, "consecutive batches share it"


def test_the_relay_caches_never_grow_past_their_cap():
    relay._TASKS.clear()
    relay._PROGRESS.clear()
    for n in range(relay.CACHE_LIMIT * 2 + 5):
        relay._TASKS[f"run_{n}"] = (str(n), "spec")
        relay._PROGRESS[("/repo", f"spec_{n}")] = (n,)
    assert len(relay._TASKS) == relay.CACHE_LIMIT and len(relay._PROGRESS) == relay.CACHE_LIMIT
    assert "run_0" not in relay._TASKS and f"run_{relay.CACHE_LIMIT * 2 + 4}" in relay._TASKS, "the oldest go first"
    relay._TASKS["run_keep"] = ("1", "s")
    for n in range(relay.CACHE_LIMIT - 1):
        assert relay._TASKS.get("run_keep")  # a read keeps an entry young
        relay._TASKS[f"more_{n}"] = ("2", "s")
    assert "run_keep" in relay._TASKS
    relay._TASKS.clear()
    relay._PROGRESS.clear()


def test_the_relay_caches_survive_many_threads():
    import threading

    relay._TASKS.clear()
    failures = []

    def hammer(offset):
        try:
            for n in range(2000):
                key = f"run_{offset}_{n % 1500}"
                relay._TASKS[key] = (str(n), None)
                relay._TASKS.get(key)
                key in relay._TASKS
        except Exception as exc:  # a race shows up as RuntimeError or KeyError
            failures.append(exc)

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not failures and len(relay._TASKS) <= relay.CACHE_LIMIT
    relay._TASKS.clear()
