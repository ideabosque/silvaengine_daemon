"""Managed asynchronous work for persistent daemon deployments."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextvars
import threading
from typing import Any, Callable, Coroutine


_blocking_slots = threading.BoundedSemaphore(64)


async def run_blocking(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run blocking work without pinning a loop or an interpreter shutdown."""
    if not _blocking_slots.acquire(blocking=False):
        raise RuntimeError("Blocking worker capacity exhausted")
    result: concurrent.futures.Future = concurrent.futures.Future()
    execution_context = contextvars.copy_context()

    def invoke() -> None:
        try:
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(execution_context.run(function, *args, **kwargs))
                except BaseException as error:
                    result.set_exception(error)
        finally:
            _blocking_slots.release()

    try:
        threading.Thread(target=invoke, name="daemon-blocking-work", daemon=True).start()
    except BaseException:
        _blocking_slots.release()
        raise
    return await asyncio.wrap_future(result)


class AsyncRuntime:
    """Own a persistent loop independently of temporary request loops.

    This is a process service, not a durable queue. Callers must commit work
    intent before scheduling and define their own recovery policy.
    """

    def __init__(self, name: str = "daemon-async") -> None:
        self._ready = threading.Event()
        self._closed = False
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("Async runtime did not start")
        atexit.register(self.close)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            self._loop.close()

    def submit(self, coroutine: Coroutine[Any, Any, Any]) -> concurrent.futures.Future:
        with self._lock:
            if self._closed or self._loop is None:
                coroutine.close()
                raise RuntimeError("Async runtime is closed")
            return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    async def call(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        if asyncio.get_running_loop() is self._loop:
            return await coroutine
        return await asyncio.shield(asyncio.wrap_future(self.submit(coroutine)))

    def close(self, timeout: float = 5.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._loop is None:
            return

        async def stop() -> None:
            pending = [
                task for task in asyncio.all_tasks()
                if task is not asyncio.current_task()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=max(0.01, timeout * 0.9))

        if threading.current_thread() is self._thread:
            raise RuntimeError("Close the runtime from its owning service thread")
        try:
            asyncio.run_coroutine_threadsafe(stop(), self._loop).result(timeout=timeout)
        except (concurrent.futures.TimeoutError, RuntimeError):
            pass
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=timeout)
            atexit.unregister(self.close)
