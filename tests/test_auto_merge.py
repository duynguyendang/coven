"""Auto-merge (opt-in): White Hat, Black Hat and the Elder Witch review every build; changes go back to the Dev;
three passes go to the Chair, and on her decision the host merges and pushes only what is qualified."""

from __future__ import annotations

from coven import board, host, specmap
from tests.test_host import FakeCloud, Runner, builds_cart, git, origin, repo  # noqa: F401 - fixtures

MERGE = lambda cwd, prompt: ("All three passed; it is small and tested.\nDECISION: merge", None)  # noqa: E731


def submitted(repo, cloud):
    """Build shop#1 and return its host record (submitted, with its three review jobs on the board)."""
    result = host.execute(repo, specmap.load(repo)["shop#1"], "green-witch", Runner({"green-witch": builds_cart}))
    assert result["action"] == "submitted" and len(result["reviews"]) == 3
    return host.load(repo)["shop#1"]


def board_with(record, verdicts, state="answered"):
    """A board view where each review job of the record has answered with the given verdicts (white, black, elder)."""
    agents_ = ["white-hat", "black-hat", "elder-witch"]
    tasks = [{"task_id": job.split("#")[1], "agent": a, "doer_state": state, "doer_verdict": v,
              "doer_detail": f"verdict: {v or 'none'} — {a} says so", "review_of": "shop#1"} for job, a, v in zip(record["review_jobs"], agents_, verdicts)]
    return {"specs": [{"spec": "council", "tasks": tasks}], "notes": []}


def settle(repo, record, view, runner, chat=None):
    reworked = []
    result = host.settle_reviews(repo, "shop#1", record, view, chat or {"messages": []}, [], runner, lambda ref, said: reworked.append((ref, said)))
    return result, reworked


def test_every_build_gets_three_reviewers_with_a_verdict_asked(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    assert sorted(c["agent"] for c in cloud.created) == ["black-hat", "elder-witch", "white-hat"]
    assert all(c["review_of"] == "shop#1" and c["branch"] == "coven/shop-1" and c["expects"] == "review" for c in cloud.created)
    assert record["review_round"] == 1 and len(record["review_jobs"]) == 3
    task = {"task_id": "x", "title": "Test shop#1", "review_of": "shop#1", "branch": "coven/shop-1"}
    assert "VERDICT: pass" in host.job_prompt(task, "white-hat", "wsl-1", None)


def test_a_reviewer_verdict_is_read_from_her_last_line():
    assert host.verdict_of("1. Tests pass.\nVERDICT: pass") == ("pass", "")
    assert host.verdict_of("VERDICT: changes — total() ignores refunds") == ("changes", "total() ignores refunds")
    assert host.verdict_of("I think it is fine") == (None, "")


def test_while_reviewers_work_nothing_happens(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    assert settle(repo, record, board_with(record, ["pass", None, None], state="working"), Runner()) == (None, [])


def test_three_passes_and_the_chairs_decision_merge_and_push(repo, origin, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    monkeypatch.setenv("COVEN_MERGE_CHECK", "test -f src/cart/total.py")
    merged = []
    monkeypatch.setattr(board, "task_merged", lambda root, ref, branch, commit, base, reviewers, decided_by, author=None: merged.append((ref, branch, base, reviewers, decided_by)) or {})
    record = submitted(repo, cloud)
    git(repo, "push", "-q", "origin", "coven/shop-1")  # a branch that is also on origin is deleted there too
    runner = Runner({"grey-witch": MERGE})
    result, reworked = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), runner)
    assert result["action"] == "merged" and result["pushed"] and not reworked
    assert [c["agent"] for c in runner.calls] == ["grey-witch"], "the senior decides"
    assert git(origin, "log", "-1", "--format=%s", "main").startswith("Merge coven/shop-1 (shop#1)")
    assert git(origin, "show", "main:src/cart/total.py"), "the change is on origin's main"
    assert git(repo, "rev-parse", "main") == git(origin, "rev-parse", "main"), "a clean working copy on main follows"
    assert not git(repo, "branch", "--list", "coven/shop-1") and not git(repo, "ls-remote", "--heads", "origin", "coven/shop-1")
    assert merged == [("shop#1", "coven/shop-1", "main", ["white-hat", "black-hat", "elder-witch"], "grey-witch")]
    assert "shop#1" not in host.load(repo) and any("Merged shop#1 into main" in n["note"] for n in cloud.notes)


def test_changes_go_back_to_the_dev_and_the_next_round_is_reviewed_again(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    result, reworked = settle(repo, record, board_with(record, ["pass", "changes", "pass"]), Runner())
    assert result == {"action": "rework", "task": "shop#1", "round": 2}
    (ref, said), = reworked
    assert ref == "shop#1" and said[0]["kind"] == "review" and "black-hat says so" in said[0]["message"]
    # The rework itself, as the host runs it: submitted again, the next round of reviewers is asked.
    cloud.created.clear()
    again = host.execute(repo, specmap.load(repo)["shop#1"], "green-witch", Runner({"green-witch": lambda cwd, p: ((cwd / "src" / "cart" / "total.py").write_text("x = 2\n"), ("fixed", None))[1]}), feedback=said)
    assert again["action"] == "submitted" and again["rework"]
    assert host.load(repo)["shop#1"]["review_round"] == 2 and {c["task_id"][-1] for c in cloud.created} == {"2"}


def test_after_two_reworks_a_person_decides(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = {**submitted(repo, cloud), "review_round": host.MAX_REVIEW_ROUNDS}
    result, reworked = settle(repo, record, board_with(record, ["changes", "pass", "pass"]), Runner())
    assert result["action"] == "held" and "after 2 reworks" in result["why"] and not reworked


def test_a_persons_reject_stops_it(repo, origin, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    chat = {"messages": [{"role": "human", "task": "shop#1", "kind": "reject", "message": "not like this", "author": "duy", "ts": "9999-01-01T00:00:00Z"}]}
    runner = Runner({"grey-witch": MERGE})
    result, _ = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), runner, chat)
    assert result["action"] == "held" and "reject" in result["why"] and not runner.calls
    assert "Merge" not in git(origin, "log", "-1", "--format=%s", "main")


def test_the_chair_can_hold_it_for_a_person(repo, origin, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    hold = Runner({"grey-witch": lambda cwd, p: ("It changes the event contract.\nDECISION: hold — a person should see the contract change", None)})
    result, _ = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), hold)
    assert result["action"] == "held" and "contract change" in result["why"]
    assert host.load(repo)["shop#1"]["review_hold"] and git(repo, "branch", "--list", "coven/shop-1"), "nothing merged, the branch stays"


def test_a_failing_project_check_on_the_merged_tree_pushes_nothing(repo, origin, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    monkeypatch.setenv("COVEN_MERGE_CHECK", "false")
    before = git(origin, "rev-parse", "main")
    record = submitted(repo, cloud)
    for n in (1, 2):  # the Chair sends it back to the Dev twice, with what failed
        result, reworked = settle(repo, host.load(repo)["shop#1"], board_with(record, ["pass", "pass", "pass"]), Runner({"grey-witch": MERGE}))
        assert result["action"] == "rework" and "failed on the merged tree" in result["why"], result
        assert reworked and "Merge the base into your branch" in reworked[0][1][0]["message"]
        assert host.load(repo)["shop#1"]["merge_reworks"] == n
    result, reworked = settle(repo, host.load(repo)["shop#1"], board_with(record, ["pass", "pass", "pass"]), Runner({"grey-witch": MERGE}))
    assert result["action"] == "held" and "failed on the merged tree" in result["why"] and not reworked, "then a person decides"
    assert git(origin, "rev-parse", "main") == before and git(repo, "branch", "--list", "coven/shop-1")


def test_a_merge_held_before_this_host_could_send_it_back_is_reworked_with_the_failing_lines(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    log = host.config.coven_dir(repo) / "data" / "merge-check-shop-1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("ok 1 - fine\nnot ok 70 - board: a merged task says by whom\nFAILED tests/test_x.py::test_y - assert 1 == 2\n")
    record = host._update(repo, "shop#1", review_hold="`make verify` failed on the merged tree; see merge-check-shop-1.log")
    result, reworked = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), Runner())
    assert result["action"] == "rework"
    message = reworked[0][1][0]["message"]
    assert "not ok 70 - board: a merged task says by whom" in message and "FAILED tests/test_x.py::test_y" in message
    assert not host.load(repo)["shop#1"].get("review_hold")


def test_check_failures_reads_pytest_node_and_tsc_lines(tmp_path):
    log = tmp_path / "m.log"
    log.write_text("x\nsrc/a.ts(3,1): error TS2304: Cannot find name 'y'.\n# coven cloud: unhandled error: Error: boom\nnot ok 2 - z\n")
    assert host.check_failures(log) == ["src/a.ts(3,1): error TS2304: Cannot find name 'y'.", "not ok 2 - z"]


def test_no_chair_on_this_host_holds_it(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    (repo / ".kiro" / "agents" / "grey-witch.json").unlink()
    result, _ = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), Runner())
    assert result["action"] == "held" and "no Grey Witch" in result["why"]


def test_a_hold_is_said_once_and_then_left_to_a_person(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    (repo / ".kiro" / "agents" / "grey-witch.json").unlink()
    settle(repo, record, board_with(record, ["pass", "pass", "pass"]), Runner())
    held = host.load(repo)["shop#1"]
    assert settle(repo, held, board_with(held, ["pass", "pass", "pass"]), Runner()) == (None, [])
    assert sum("Auto-merge holds" in n["note"] for n in cloud.notes) == 1


def test_a_host_without_auto_merge_only_asks_for_reviews(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    cloud.specs = board_with(record, ["pass", "pass", "pass"])["specs"]
    h = host.Host(repo, slots=1, runner=Runner({"grey-witch": MERGE}), only=["grey-witch"])
    assert "settled" not in h.tick() and git(repo, "branch", "--list", "coven/shop-1")
    h.auto_merge = True
    monkeypatch.setenv("COVEN_MERGE_CHECK", "true")
    assert h.tick()["settled"][0]["action"] == "merged"


def test_no_verdict_is_a_hold_and_the_status_line_is_read_when_the_field_is_missing(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    view = board_with(record, ["pass", "pass", None])
    result, reworked = settle(repo, record, view, Runner())
    assert result["action"] == "held" and "no verdict" in result["why"] and not reworked
    view = board_with(record, ["pass", "pass", "pass"])
    for t in view["specs"][0]["tasks"]:
        t["doer_verdict"] = None  # an older cloud: only the status line carries it
    assert host.review_state(view, record["review_jobs"])[record["review_jobs"][0]]["verdict"] == "pass"


def test_a_plans_steps_go_in_order_built_and_merged_one_after_the_other(repo, monkeypatch):
    cloud = FakeCloud().install(monkeypatch)
    step = lambda n, **k: {"task_id": f"r1-1b{n}", "title": f"Step {n}", "agent": "green-witch", "paths": ["src/cart/"], "verify": "true",  # noqa: E731
                           "detail": "do it", "from_plan": "council#r1-1", "approved_by": "duy", **k}
    view = {"specs": [{"spec": "council", "tasks": [step(1), step(2)]}], "notes": [], "claims": []}
    assert host.plan_waits_for(view, "council#r1-1b1") is None
    assert host.plan_waits_for(view, "council#r1-1b2") == "council#r1-1b1"
    monkeypatch.setattr(board, "read", lambda root: view)
    h = host.Host(repo, slots=2, runner=Runner({"green-witch": builds_cart}), only=["green-witch"])
    h.run(once=True)
    assert "council#r1-1b1" in host.load(repo) and "council#r1-1b2" not in host.load(repo), "step 2 waits for step 1"
    view["specs"][0]["tasks"][0]["doer_state"] = "done"
    assert host.plan_waits_for(view, "council#r1-1b2") is None, "once step 1 is merged, step 2 may start"


def test_a_persons_accept_merges_on_a_host_without_auto_merge_under_the_same_checks(repo, origin, monkeypatch):
    from coven import config
    cloud = FakeCloud().install(monkeypatch)
    monkeypatch.setenv("COVEN_MERGE_CHECK", "test -f src/cart/total.py")
    merged = []
    monkeypatch.setattr(board, "task_merged", lambda root, ref, branch, commit, base, reviewers, decided_by, author=None: merged.append((ref, reviewers, decided_by, author)) or {})
    record = submitted(repo, cloud)
    view = board_with(record, ["pass", "changes", None])  # a person may accept what the reviewers did not all pass
    accept = {"decision": "accept", "state": "requested", "branch": "coven/shop-1", "host_id": config.host_id(repo), "by": "duy", "request_id": "evt_acc1"}
    view["specs"].append({"spec": "shop", "tasks": [{"task_id": "1", "accept": accept}]})
    h = host.Host(repo, slots=1, runner=Runner(), out=lambda *a: None)  # no --auto-merge
    done = h._accepts(view)
    assert [d["action"] for d in done] == ["merged"]
    assert git(origin, "log", "-1", "--format=%s", "main") == "Merge coven/shop-1 (shop#1): reviewed and passed by White Hat Witch — Tester; merged by duy's Accept"
    assert merged == [("shop#1", ["white-hat"], "person", "duy")]
    assert h._accepts(view) == [], "once per request"


def test_an_accept_that_fails_the_project_check_holds_and_pushes_nothing(repo, origin, monkeypatch):
    from coven import config
    cloud = FakeCloud().install(monkeypatch)
    monkeypatch.setenv("COVEN_MERGE_CHECK", "false")
    record = submitted(repo, cloud)
    before = git(origin, "rev-parse", "main")
    view = board_with(record, ["pass", "pass", "pass"])
    view["specs"].append({"spec": "shop", "tasks": [{"task_id": "1", "accept": {"decision": "accept", "state": "requested", "host_id": config.host_id(repo), "by": "duy", "request_id": "evt_acc2"}}]})
    (result,) = host.Host(repo, slots=1, runner=Runner(), out=lambda *a: None)._accepts(view)
    assert result["action"] != "merged" and git(origin, "rev-parse", "main") == before
    assert any("failed on the merged tree" in n["note"] for n in cloud.notes)


def test_a_review_job_asks_for_severity_and_a_rework_numbers_what_to_fix():
    job = {"task_id": "j1", "title": "Attack", "detail": "d", "review_of": "shop#1", "branch": "coven/shop-1"}
    text = host.job_prompt(job, "black-hat", "h", None)
    assert "VERDICT: changes — [P0|P1]" in text and "any P0 or P1 means `changes`" in text and "rules_read" in text
    task = {"spec": "shop", "task_id": "1", "title": "t", "paths": ["src/"], "verify": "true"}
    feedback = [{"from": "Black Hat", "kind": "review", "message": "[P0] x.py:3 leaks"}, {"from": "White Hat", "kind": "review", "message": "[P1] no test"}]
    text = host.prompt_for(task, "green-witch", "h", feedback=feedback)
    assert "R1. Black Hat" in text and "R2. White Hat" in text and "name the ids you addressed" in text


def test_the_check_on_the_merged_tree_sees_the_installed_dependencies(repo, origin, monkeypatch):
    """A fresh worktree has no node_modules: without the links `tsc` is missing and a good branch is held for nothing."""
    cloud = FakeCloud().install(monkeypatch)
    (repo / "server").mkdir()
    (repo / "server" / "package.json").write_text("{}\n")
    git(repo, "add", "server")
    git(repo, "commit", "-m", "server")
    (repo / "server" / "node_modules").mkdir()
    monkeypatch.setenv("COVEN_MERGE_CHECK", "test -d server/node_modules")
    record = submitted(repo, cloud)
    result, _ = settle(repo, record, board_with(record, ["pass", "pass", "pass"]), Runner({"grey-witch": MERGE}))
    assert result["action"] == "merged", result


def test_the_chair_is_told_how_merging_works_here_and_what_waits(repo):
    waiting = ["shop#1 on coven/shop-1: in review"]
    ask = {"message_id": "m1", "message": "merge all branches when you are done", "kind": "ask", "author": "duy"}
    on = host.triage_prompt(ask, "h", repo, None, {"merge": {"auto": True, "waiting": waiting}})
    assert "auto-merge is ON" in on and "shop#1 on coven/shop-1: in review" in on and "Never say merging is not a council job" in on
    off = host.triage_prompt(ask, "h", repo, None, {"merge": {"auto": False, "waiting": []}})
    assert "auto-merge is OFF" in off and "Accept and merge" in off and "- none" in off


def test_a_new_chat_starts_the_chairs_conversation_from_the_last_marker():
    from coven import council

    said = lambda i, kind="ask", role="human": {"message_id": f"m{i}", "role": role, "kind": kind, "message": f"text {i}"}  # noqa: E731
    messages = [said(1), said(2, "answer", "council"), {**said(3, "new"), "message": "New chat"}, said(4), said(5, "answer", "council"), said(6)]
    assert [m["message_id"] for m in council.current_chat(messages)] == ["m4", "m5", "m6"]
    assert [m["message_id"] for m in council.current_chat(messages[:2])] == ["m1", "m2"], "no marker: the whole chat"


def test_a_failed_review_is_waited_for_then_held_and_the_hold_lifts_when_it_ran_again(repo, monkeypatch):  # noqa: F811
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    cut_off = board_with(record, ["pass", None, "pass"])
    cut_off["specs"][0]["tasks"][1]["doer_state"] = "failed"  # the Black Hat's run hit a usage limit
    assert settle(repo, record, cut_off, Runner())[0] is None, "the Chair queues a cut-off run again: wait for it"
    record = host.load(repo)["shop#1"]
    assert record.get("review_failed_at") and not record.get("review_hold")
    later = host.time.time() + host.REVIEW_FAIL_WAIT + 1
    monkeypatch.setattr(host.time, "time", lambda: later)
    assert settle(repo, record, cut_off, Runner())[0]["action"] == "held"
    record = host.load(repo)["shop#1"]
    assert record["review_hold"].startswith(host.REVIEW_UNFINISHED)
    unheld = []
    monkeypatch.setattr(host, "merge_qualified", lambda *a, **k: unheld.append(a[1]) or {"action": "merged"})
    settle(repo, record, board_with(record, ["pass", "pass", "pass"]), Runner({"grey-witch": MERGE}))
    assert unheld == ["shop#1"], "it ran again and passed: the hold is over and the Chair's merge goes on"


def test_a_review_closed_on_the_board_counts_as_finished_not_as_still_working(repo, monkeypatch):  # noqa: F811
    cloud = FakeCloud().install(monkeypatch)
    record = submitted(repo, cloud)
    view = board_with(record, ["pass", "pass", "pass"])
    view["specs"][0]["tasks"][0].update(doer_state="done", doer_verdict=None, doer_detail="autonomous-signoff: reconciled")
    result, _ = settle(repo, record, view, Runner())
    assert result and result["action"] == "held" and "no verdict" in result["why"], "a hold a person sees, never a wait forever"
    unheld = []
    monkeypatch.setattr(host, "merge_qualified", lambda *a, **k: unheld.append(a[1]) or {"action": "merged"})
    settle(repo, host.load(repo)["shop#1"], board_with(record, ["pass", "pass", "pass"]), Runner({"grey-witch": MERGE}))
    assert unheld == ["shop#1"], "a person retried the silent review and it gave a verdict: the hold lifts"


def test_the_chair_sees_the_branch_diff_she_decides_on(repo, monkeypatch):  # noqa: F811
    cloud = FakeCloud().install(monkeypatch)
    monkeypatch.setattr(host, "merge_qualified", lambda *a, **k: {"action": "merged"})
    record = submitted(repo, cloud)
    seen = []
    settle(repo, record, board_with(record, ["pass", "pass", "pass"]),
           Runner({"grey-witch": lambda cwd, prompt: seen.append(prompt) or ("ok\nDECISION: merge", None)}))
    assert seen and "src/cart/total.py" in seen[0] and "```diff" in seen[0], "the branch is not checked out where she runs"
