"""Turning exceptions into something an operator can act on at 06:45.

Everything that talks to Upwork runs inside the MCP transport's anyio task group,
and anyio re-raises whatever happened inside it as an `ExceptionGroup`. Python's
`str()` of that group is "unhandled errors in a TaskGroup (1 sub-exception)" — the
same sentence whether the token expired, the API 500'd, or a bug in the drafting
code raised a TypeError. Reporting it verbatim is how a run fails for two days
without anyone learning why, so nothing user-facing may format an exception with
plain `{exc}`; use `unwrap` (one line, for Telegram and the CLI) or `detail`
(with tracebacks, for the `runs.error` column).
"""

from __future__ import annotations

import traceback
from typing import TypeVar

_E = TypeVar("_E", bound=BaseException)


def unwrap(exc: BaseException) -> str:
    """A one-line description with exception groups flattened to their leaves.

    Nested groups flatten too — the MCP transport nests them two deep when the
    failure happens during connection setup. `__cause__` is followed because the
    client wraps transport errors in `UpworkError(... ) from exc`, and the cause is
    usually the half that names the real problem.
    """
    if isinstance(exc, BaseExceptionGroup):
        inner = "; ".join(unwrap(e) for e in exc.exceptions)
        # A single-child group adds nothing but noise; drop the wrapper entirely.
        return inner if len(exc.exceptions) == 1 else f"{len(exc.exceptions)} errors: {inner}"

    described = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    if exc.__cause__ is not None:
        described += f" (caused by {unwrap(exc.__cause__)})"
    return described


def detail(exc: BaseException, *, limit: int = 4000) -> str:
    """The one-line summary plus tracebacks, for the `runs.error` column.

    The summary leads because the column is read truncated — `/status` shows the
    first 400 characters — and the traceback is trimmed from the *front*, since the
    frames that matter are the innermost ones at the end.
    """
    summary = unwrap(exc)
    formatted = "".join(traceback.format_exception(exc))
    room = limit - len(summary) - 2
    if room < len(formatted):
        formatted = "…" + formatted[-max(room - 1, 0):]
    return f"{summary}\n\n{formatted}"


def find(exc: BaseException, wanted: type[_E]) -> _E | None:
    """The first `wanted` inside `exc`, looking through groups and `__cause__`.

    `except SomeError` does not match an `ExceptionGroup` that contains one, so a
    catch-by-type around anything that touches the MCP transport silently never
    fires — the handler is dead code and the generic branch answers instead. Catch
    `Exception` and ask this which kind it really was.
    """
    if isinstance(exc, wanted):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            if (found := find(child, wanted)) is not None:
                return found
    if exc.__cause__ is not None:
        return find(exc.__cause__, wanted)
    return None
