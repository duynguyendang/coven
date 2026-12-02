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
