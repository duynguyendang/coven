"""Classify a stuck task from explicit evidence (standard library only).

Every evidence field is tri-state: True, False, or None (not checked / not
known). Only an explicit value counts. Missing evidence never cancels or
reworks a task; it gives "unknown".
"""
from __future__ import annotations

NEEDS_WORK = "needs-work"
DONE_MERGED = "done-merged"
SUPERSEDED = "superseded"
OBSOLETE = "obsolete"
UNKNOWN = "unknown"
CLASSES = (NEEDS_WORK, DONE_MERGED, SUPERSEDED, OBSOLETE, UNKNOWN)


def classify_stuck(
    state: str | None = None,
    branch_known_locally: bool | None = None,
    tip_in_base: bool | None = None,
    later_merged_task_same_paths: bool | None = None,
    task_still_in_tasks_md: bool | None = None,
) -> str:
    """Return one of CLASSES. `state` is informational: a host being offline
    or a state alone is never evidence to cancel."""
    if tip_in_base is True:
        return DONE_MERGED
    if later_merged_task_same_paths is True:
        return SUPERSEDED
    if task_still_in_tasks_md is False:
        return OBSOLETE
    if branch_known_locally is not True:
        return UNKNOWN
    if (tip_in_base is False and later_merged_task_same_paths is False
            and task_still_in_tasks_md is True):
        return NEEDS_WORK
    return UNKNOWN
