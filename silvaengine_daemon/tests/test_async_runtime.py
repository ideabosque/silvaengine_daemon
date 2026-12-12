import asyncio
import contextvars
import threading

import pytest

from silvaengine_daemon.async_runtime import AsyncRuntime, run_blocking


def test_runtime_survives_temporary_request_loop():
    runtime = AsyncRuntime()
    release = threading.Event()
    finished = threading.Event()

    async def work():
        while not release.is_set():
            await asyncio.sleep(0.005)
        finished.set()

    async def request():
        runtime.submit(work())
        return "accepted"

    try:
        assert asyncio.run(request()) == "accepted"
        assert not finished.is_set()
        release.set()
        assert finished.wait(1)
    finally:
        runtime.close()


def test_runtime_shutdown_cancels_work_and_runs_cleanup():
    runtime = AsyncRuntime()
    started = threading.Event()
    cleaned = threading.Event()

    async def work():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    runtime.submit(work())
    assert started.wait(1)
    runtime.close()
    assert cleaned.is_set()
    with pytest.raises(RuntimeError, match="closed"):
        runtime.submit(work())


@pytest.mark.asyncio
async def test_blocking_worker_keeps_event_loop_responsive_and_propagates_context():
    context = contextvars.ContextVar("test_context", default="missing")
    context.set("tenant-a")
    started = threading.Event()
    release = threading.Event()

    def work():
        started.set()
        release.wait(1)
        return context.get()

    task = asyncio.create_task(run_blocking(work))
    while not started.is_set():
        await asyncio.sleep(0.005)
    assert not task.done()
    release.set()
    assert await task == "tenant-a"


@pytest.mark.asyncio
async def test_blocking_worker_propagates_errors():
    def fail():
        raise ValueError("backend failed")

    with pytest.raises(ValueError, match="backend failed"):
        await run_blocking(fail)
