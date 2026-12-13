import asyncio
import logging
import os
import signal
import time

from google_adk_agent import shutdown_diagnostics as sd


def test_completed_stage_is_untracked():
    assert asyncio.run(sd.run_in_thread("report", "2026-12-07", lambda x: x + 1, 1)) == 2
    assert sd.active_stages() == []


def test_cancelled_request_keeps_thread_and_logs(caplog):
    caplog.set_level(logging.INFO)

    async def main():
        task = asyncio.create_task(sd.run_in_thread("report", "2026-12-07", time.sleep, 0.5))
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert any("request_open=False" in s for s in sd.active_stages())
        await asyncio.sleep(0.6)

    asyncio.run(main())
    assert "ADK stage request ended" in caplog.text
    assert "ADK stage finished after its request ended" in caplog.text
    assert sd.active_stages() == []


def test_sigterm_logged_and_chained(caplog):
    caplog.set_level(logging.INFO)
    calls = []
    old = signal.signal(signal.SIGTERM, lambda s, f: calls.append(s))
    try:
        sd.install_sigterm_logger()
        sd.install_sigterm_logger()  # idempotent
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.05)
        assert calls == [signal.SIGTERM]
        assert "SIGTERM received" in caplog.text
    finally:
        signal.signal(signal.SIGTERM, old)


def test_request_ended_logs_request_total_and_stages(caplog):
    caplog.set_level(logging.INFO)

    async def main():
        await sd.run_in_thread("extract", "2026-12-08", time.sleep, 0.05, request="inv-1")
        task = asyncio.create_task(sd.run_in_thread("cluster-summary", "2026-12-08", time.sleep, 0.4,
                                                    request="inv-1"))
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.5)

    asyncio.run(main())
    line = next(r.getMessage() for r in caplog.records if "ADK stage request ended" in r.getMessage())
    assert "stage=cluster-summary" in line
    assert "request_elapsed_s=" in line
    assert "request_stages=extract:0s,cluster-summary:0s(running)" in line
    assert "outcome=completed" in caplog.text


def test_same_stage_resent_joins_the_running_thread(caplog):
    caplog.set_level(logging.INFO)
    runs = []

    def work(value):
        runs.append(value)
        time.sleep(0.4)
        return {"value": value}

    async def main():
        first = asyncio.create_task(sd.run_in_thread("cluster-summary", "2026-12-09", work, 1, request="a"))
        await asyncio.sleep(0.1)
        first.cancel()  # the request ends; the thread keeps running
        try:
            await first
        except asyncio.CancelledError:
            pass
        second = await sd.run_in_thread("cluster-summary", "2026-12-09", work, 2, request="b")
        third = await sd.run_in_thread("cluster-summary", "2026-12-09", work, 3, request="c")
        return second, third

    second, third = asyncio.run(main())
    assert second == {"value": 1}      # the re-sent request got the running stage's result
    assert third == {"value": 3}       # once finished, a new call runs again
    assert runs == [1, 3]
    assert "ADK stage joined a running stage stage=cluster-summary" in caplog.text
    assert sd.active_stages() == []


def test_failure_reaches_the_caller_and_the_joiner():
    def boom():
        time.sleep(0.2)
        raise ValueError("Cluster summary omitted its required executive summary")

    async def main():
        first = asyncio.create_task(sd.run_in_thread("cluster-summary", "2026-12-10", boom))
        await asyncio.sleep(0.05)
        joined = asyncio.create_task(sd.run_in_thread("cluster-summary", "2026-12-10", boom))
        return await asyncio.gather(first, joined, return_exceptions=True)

    results = asyncio.run(main())
    assert all(isinstance(r, ValueError) for r in results)
