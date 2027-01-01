"""An invocation-local dispatch check shared by the analysis adapters."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from mailbrief.infra.tasks import OperationStopped

type Check = Callable[[], Awaitable[bool]]
_live: ContextVar[Check | None] = ContextVar("brief_attempt", default=None)


@contextmanager
def dispatch_scope(check: Check | None) -> Iterator[None]:
    """A concurrent draft, brief or model call cannot replace another run's guard."""
    token = _live.set(check)
    try:
        yield
    finally:
        _live.reset(token)


async def before_attempt() -> None:
    """Run *after* any retry delay or local startup, before counting or posting."""
    check = _live.get()
    if check is not None and not await check():
        raise OperationStopped()
