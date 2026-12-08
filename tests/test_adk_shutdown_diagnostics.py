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
