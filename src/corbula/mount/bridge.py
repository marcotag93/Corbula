"""Run coroutines from synchronous WinFsp callbacks on the app event loop.

WinFsp invokes filesystem operations from its own worker threads, but Telethon
and SQLAlchemy are async and bound to a single event loop. :class:`AsyncBridge`
marshals a coroutine onto that loop and blocks for its result, so the WinFsp
thread sees an ordinary synchronous call.

:class:`LoopThread` owns a dedicated loop in a daemon thread; it is used by the
tests and by a standalone mount. In the full app the bridge instead wraps the
loop the FastAPI/Telethon client already runs on, so a single Telethon client
(and one session file) is shared.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from typing import TypeVar

_T = TypeVar("_T")

_DEFAULT_TIMEOUT = 300.0


class AsyncBridge:
    """Block-call an async coroutine on a foreign event loop from a thread."""

    def __init__(self, loop: asyncio.AbstractEventLoop, timeout: float = _DEFAULT_TIMEOUT) -> None:
        self._loop = loop
        self._timeout = timeout

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def run(
        self,
        coro: Coroutine[object, object, _T],
        *,
        timeout: float | None = None,
        cancel_on_timeout: bool = False,
    ) -> _T:
        """Run ``coro`` on the bridged loop and block for its result.

        ``cancel_on_timeout`` cancels the scheduled coroutine if the wait times
        out, instead of leaving it running on the loop. Write callbacks set it so
        a stuck operation (e.g. a blocked loop — the 2026-06-01 deadlock mode)
        fails fast and cleanly rather than orphaning work or wedging unmount.
        """
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(self._timeout if timeout is None else timeout)
        except TimeoutError:  # on 3.11 this is concurrent.futures.TimeoutError
            if cancel_on_timeout:
                future.cancel()
            raise


class LoopThread:
    """A dedicated asyncio loop running in a daemon thread."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mount-loop", daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.call_soon(self._ready.set)
        self._loop.run_forever()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def bridge(self, timeout: float = _DEFAULT_TIMEOUT) -> AsyncBridge:
        return AsyncBridge(self._loop, timeout=timeout)

    def stop(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5.0)
        self._loop.close()
