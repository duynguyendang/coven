"""A host runs agents: `coven host run`.

A host is a machine with a name (`wsl-1f3a`). It is not a worker; it hosts agents (the personas)
and runs up to `slots` of them at once. Each tick it looks at the coven board:

1. keeps its claims alive, and lets go of tasks people merged or ticked done;
2. for tasks it submitted that people answered (reject, idea, suggestion), runs the same agent
   again on the same branch;
3. takes **requests** from the council chat (a person's `do`, addressed to a witch): claimed
   as `chat#<message id>` for that witch, run read-only (think) or in a throw-away checkout
   (inspect), and answered in the chat in at most eight short messages;
4. when a person's request names no witch, the Chair (Grey Witch) understands it, splits it into
   jobs and puts each on the board as a task of the spec `council` for the witch it needs;
   hosts then take those tasks like any other (the same claims, statuses and answers);
5. while it has a free slot and fewer than `review_limit` tasks wait for people, takes the next
   ready task whose agent it can run: the agent the task asks for (`_Agent:_`, default the Dev),
   claimed for that agent, run as that agent. The cloud still only refuses collisions.

What an agent does depends on its kind (`agents.py`). A `build` agent works in its own git
worktree on its own branch `coven/<spec>-<task>`; the host (not the model) checks the task's
`_Paths:_`, runs its `_Verify:_`, commits **locally** and asks for review. It never pushes. An
`inspect` or `think` agent answers in one board note under its own name; inspect agents run in a
throw-away checkout. The claim stays until people merge the branch or tick the task done, so
nobody else takes the task meanwhile.

The model decides how; this module decides everything that must not be left to a model.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Callable

from .. import agents, board, brief, chair, config, consult, council, events, ready, redact, specmap, taskkey, verify, work

# The submodules, in dependency order. Every name any of them defines is re-exported below, so `coven.host.X` is what it was
# when this was one module (`host.py`): the CLI, the other modules and the tests use it that way.
from .common import (
    ATTEMPTS,
    CHAIR,
    CHAIR_RENEW_EVERY,
    COUNCIL_SPEC,
    DEFAULT_REVIEW_LIMIT,
    DEFAULT_SLOTS,
    HOST_LOCK,
    HostError,
    KIRO_HOST,
    MAX_JOBS,
    MAX_PLAN_TASKS,
    MAX_REVIEW_ROUNDS,
    NODE_MIN,
    PLANNER,
    PRESENCE_EVERY,
    PROGRESS_CHARS,
    PROGRESS_EVERY,
    REVIEWERS,
    RUN_TIMEOUT,
    Runner,
    SA,
    SLOW_DNS_SECONDS,
    STATE_FILE,
    SWALLOWED_REPEAT,
    VERDICT,
    hold_host_lock,
    host_lock_pid,
    load,
    marked_done,
    pinned,
    self_check,
    short_text,
    slow_dns,
    worktree_dir,
    _LOCK,
    _LOG,
    _RUNS,
    _SWALLOWED,
    _forget,
    _lease_lost,
    _note,
    _path,
    _role_warning,
    _run_stamp,
    _save,
    _slug,
    _status,
    _stop_done,
    _swallowed,
    _update,
)
from .git_ops import (
    CLOSED,
    _FAILURE_LINE,
    check_failures,
    COMMON_DEPENDENCY_DIRS,
    DEPENDENCY_DIRS,
    IN_USE,
    MAX_CARRY_BYTES,
    MAX_TAKEOVERS,
    MERGE_CHECK,
    PRUNE_EVERY,
    SCRATCH_KEEP,
    carry_changes,
    dependency_dirs,
    drop_branch,
    link_dependencies,
    merge_check,
    merge_into_base,
    prepare_worktree,
    prune_branches,
    prunes_branches,
    remove_worktree,
    stop_leftover_runs,
    task_changes,
    _branch_tasks,
    _closed_on_board,
    _drop_unused_branch,
    _origin_tip,
    _prune_origin,
    _worktree_paths,
    _worktrees,
)
from .prompts import (
    BOARD_STALE_SECONDS,
    BRAINSTORM,
    CHALLENGER,
    MAX_PREPARE,
    MAX_STEPS,
    OUTCOME_HELP,
    PREPARE_SPEC,
    REQUEST_MAX_AGE_HOURS,
    REQUEST_SPEC,
    REVIEW_DIFF_CHARS,
    ROOT_GLOBS,
    SCRIBE,
    STEP_CHARS,
    board_as_of,
    board_link,
    brainstorm_prompt,
    chair_prompt,
    challenge_prompt,
    dry_read_prompt,
    job_prompt,
    merge_blockers,
    plan_prompt,
    prepare_prompt,
    prompt_for,
    request_prompt,
    request_ref,
    review_diff,
    sa_prompt,
    steps_of,
    triage_prompt,
)
from .runner import (
    CLI_BACKOFF,
    CLI_RETRIES,
    CLOUD_POLL,
    CLOUD_REPO,
    NO_PROVIDER,
    RESUME_GONE,
    RESUME_ID,
    SESSIONS_FILE,
    SESSION_DAYS,
    TRANSIENT_CLI,
    agent_command,
    ask_witch,
    cloud_role_prompt,
    cloud_wait,
    consulting,
    forget_sessions,
    remember_session,
    resume_id,
    run_agent,
    run_cloud_agent,
    session_for,
    wait_for_branch,
    _build_env,
    _did_something,
    _env,
    _sessions,
)
from .build import (
    EMPTY_WHY,
    FAILURE_CODES,
    FAILURE_NEXT,
    MAX_CONFLICT_UPDATES,
    MAX_OUTCOMES,
    NO_CHANGE,
    OUTCOME,
    WANT_PATHS,
    base_changed,
    empty_checkout,
    execute,
    failure_code,
    failure_facts,
    merge_base,
    outcome_of,
    stall_report,
    submit_checked,
    submit_merge,
    wanted_paths,
    _GIT_ID,
    _MARKER,
    _abort_merge,
    _build,
    _build_cloud,
    _fail,
    _hold_conflict,
    _hold_conflict_cap,
    _not_done,
    _send_outcome,
    _settle_empty,
    _chat_reply,
    _settle_outcome,
    _timed,
)
from .scribe import (
    DRY_READ_ROUNDS,
    PREPARE_SAFE,
    dry_read,
    dry_read_written,
    merge_prepare,
    parse_dry_read,
    parse_prepare,
    prepare,
    prepare_steps,
    unprepared,
    _clean_path,
    _combine,
    _drop_unused_prepare,
    _write_prepare,
)
from .reviews import (
    DECISION,
    MAX_MERGE_REWORKS,
    MERGE_BROKE,
    merge_rework,
    NO_VERDICT,
    REVIEW_FAIL_WAIT,
    REVIEW_UNFINISHED,
    ask_reviews,
    live_refs,
    merge_qualified,
    plan_waits_for,
    renumbered,
    review_job_id,
    review_state,
    settle_reviews,
    stale_reviews,
    verdict_of,
    widen,
    _hold,
)
from .requests import (
    MAX_PLAN_ROUNDS,
    NOTHING_USABLE,
    SEVERITY,
    blocking,
    design_check,
    execute_job,
    execute_plan,
    execute_request,
    execute_triage,
    for_chair,
    is_triage,
    objections_of,
    open_requests,
    parse_plan,
    parse_triage,
    request_agent,
    _PAUSE_SAID,
    _chat_failure_code,
    _chat_run,
    _execute_request,
    _paused,
    _scribe_answers,
    _stage,
)
from .pushes import (
    PUSHES_FILE,
    RETRYABLE,
    failed_tasks,
    host_status,
    push_branch,
    recheck,
    reconcile,
    reconcile_start,
    retry,
    _handled_pushes,
    _remember_push,
)
from .coordinator import (
    Host,
    Runs,
)

from . import branches, build, common, coordinator, git_ops, intake, prompts, pushes, requests, reviews, runner, scribe  # noqa: E402

_MODULES = (common, git_ops, prompts, runner, build, scribe, reviews, requests, pushes, intake, branches, coordinator)


class _Package(types.ModuleType):
    """Setting a name on `coven.host` sets it in every submodule that uses it.

    Code in a submodule looks a name up in its own module, so `monkeypatch.setattr(host, "merge_qualified", fake)` (how the tests, and
    anyone embedding the host, replace a step) would not reach a caller that lives in another submodule. This makes it behave as it
    did when the host was one module: the new value is seen everywhere the name is used, and putting the old one back is too."""

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not name.startswith("__"):
            for module in _MODULES:
                if name in module.__dict__:
                    module.__dict__[name] = value

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for module in _MODULES:
            module.__dict__.pop(name, None)


sys.modules[__name__].__class__ = _Package
