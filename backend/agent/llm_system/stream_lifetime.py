"""Explicit ownership for adapters wrapping an already-open upstream stream."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Generic, TypeVar
from typing_extensions import override

_T = TypeVar("_T")


class ClosingStream(AsyncIterator[_T], Generic[_T]):
    """Close the source even when an outer generator has not been entered yet.

    aclose() on a never-started async generator does not run its finally block.
    Responses opens its HTTP source before returning the typed stream, so every
    lazy wrapper must carry that ownership explicitly across cancellation.
    """

    def __init__(self, iterator: AsyncIterator[_T], source: object) -> None:
        self.iterator = iterator
        self.source = source
        self.closed = False

    @override
    def __aiter__(self) -> ClosingStream[_T]:
        return self

    @override
    async def __anext__(self) -> _T:
        if self.closed:
            raise StopAsyncIteration
        try:
            return await self.iterator.__anext__()
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            close = getattr(self.iterator, "aclose", None)
            if close is not None:
                await close()
        finally:
            close = getattr(self.source, "aclose", None)
            if close is not None:
                await close()
