"""The TaskGroup message is the one an operator actually sees at 06:45."""

from __future__ import annotations

from agent.errors import detail, find, unwrap


def _raised(exc: BaseException) -> BaseException:
    """Give `exc` a real traceback, so detail() has something to format."""
    try:
        raise exc
    except BaseException as caught:  # noqa: BLE001 — that is the point
        return caught


def test_single_child_group_reads_as_the_child():
    group = ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("token expired")])
    assert unwrap(group) == "RuntimeError: token expired"


def test_nested_groups_flatten():
    inner = ExceptionGroup("inner", [ValueError("bad json")])
    outer = ExceptionGroup("outer", [inner])
    assert unwrap(outer) == "ValueError: bad json"


def test_several_children_are_all_named_and_counted():
    group = ExceptionGroup("g", [RuntimeError("a"), ValueError("b")])
    assert unwrap(group) == "2 errors: RuntimeError: a; ValueError: b"


def test_cause_is_followed():
    """UpworkError wraps transport failures with `from exc`; the cause names the problem."""
    try:
        try:
            raise ConnectionError("connection reset")
        except ConnectionError as exc:
            raise RuntimeError("find_jobs failed") from exc
    except RuntimeError as exc:
        assert unwrap(exc) == (
            "RuntimeError: find_jobs failed (caused by ConnectionError: connection reset)"
        )


def test_argless_exception_still_names_its_type():
    assert unwrap(KeyboardInterrupt()) == "KeyboardInterrupt"


def test_detail_leads_with_the_summary_and_keeps_the_traceback_tail():
    exc = _raised(ExceptionGroup("tg", [RuntimeError("token expired")]))
    text = detail(exc, limit=200)
    assert text.startswith("RuntimeError: token expired")
    assert len(text) <= 200
    # Truncation must keep the innermost frames, which is where the tail is.
    assert text.startswith("RuntimeError: token expired\n\n…")
    assert "RuntimeError: token expired" in text[len("RuntimeError: token expired") :]


# --------------------------------------------------------------------- find


class _Blocked(RuntimeError):
    """Stand-in for SubmissionBlocked."""


def test_find_reaches_into_a_group():
    """`except SubmissionBlocked` does not match a group holding one; find does."""
    group = ExceptionGroup("tg", [_Blocked("submission is disabled")])
    found = find(group, _Blocked)
    assert isinstance(found, _Blocked)
    assert str(found) == "submission is disabled"


def test_find_reaches_through_nesting_and_causes():
    try:
        try:
            raise _Blocked("disabled")
        except _Blocked as exc:
            raise RuntimeError("wrapped") from exc
    except RuntimeError as exc:
        group = ExceptionGroup("outer", [ExceptionGroup("inner", [exc])])
        assert isinstance(find(group, _Blocked), _Blocked)


def test_find_returns_none_when_absent():
    assert find(ExceptionGroup("tg", [ValueError("nope")]), _Blocked) is None


def test_find_matches_a_bare_exception_too():
    exc = _Blocked("disabled")
    assert find(exc, _Blocked) is exc
