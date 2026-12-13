import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from spark_console import browser_capacity
from spark_console.browser_capacity import BrowserBudget, MIB
from spark_console.worker import dispatch_sends


def test_capacity_limits_and_recovery(monkeypatch):
    memory = {"total_bytes": 768 * MIB, "used_bytes": 240 * MIB, "source": "cgroup_v2"}
    monkeypatch.setattr(browser_capacity, "_memory_metrics", lambda: memory)
    sample = Mock(return_value=(0, 1))
    monkeypatch.setattr(browser_capacity, "_read_cgroup_cpu_sample", sample)
    budget = BrowserBudget(4, sending=True)
    assert budget.limit(now=0) == 1
    sample.return_value = (100000, 1)
    assert budget.limit(now=1) == 2
    assert budget.limit(now=1.1) == 2
    sample.return_value = (1000000, 1)
    assert budget.limit(now=2) == 1
    assert budget.limit(now=5) == 1
    assert budget.limit(now=13) == 2
    memory["used_bytes"] = 650 * MIB
    assert budget.limit(now=14) == 1
    assert BrowserBudget(2).limit(now=14) == 1
    memory["used_bytes"] = 200 * MIB
    assert budget.limit(now=25) == 2
    sample.return_value = None
    assert budget.limit(now=26) == 1
    assert BrowserBudget(1).limit(now=27) == 1


def test_sender_needs_measured_container_capacity_and_fresh_cpu_deltas(monkeypatch):
    memory = {"total_bytes": 2048 * MIB, "used_bytes": 180 * MIB, "source": "proc_meminfo"}
    monkeypatch.setattr(browser_capacity, "_memory_metrics", lambda: memory)
    sample = Mock(return_value=(50000, 1))
    monkeypatch.setattr(browser_capacity, "_read_cgroup_cpu_sample", sample)
    budget = BrowserBudget(4, sending=True)
    assert budget.limit(now=0) == budget.limit(now=1) == 1
    memory["source"] = "cgroup_v2"
    assert budget.limit(now=2) == 4
    sample.return_value = (1, 1)
    assert budget.limit(now=3) == 1
    assert budget.limit(now=4) == 4
    sample.return_value = (500, 2)
    assert budget.limit(now=5) == 1
    memory["used_bytes"] = None
    assert budget.limit(now=6) == 1


def test_reduced_capacity_reclaims_the_idle_slot_even_if_first():
    async def exercise():
        stop, both, close_idle, finish = [asyncio.Event() for _ in range(4)]
        first, second, budget = AsyncMock(), AsyncMock(), Mock()
        budget.limit.return_value = 2
        calls = []
        first.close_session.side_effect = close_idle.set

        async def run_once(*, executor):
            calls.append(executor)
            if executor is first:
                await both.wait()
            else:
                budget.limit.return_value = 1
                both.set()
                await finish.wait()
            return object()

        worker = SimpleNamespace(executor=first, run_once=run_once,
                                 settings=SimpleNamespace(worker_concurrency=2, worker_poll_seconds=10))
        task = asyncio.create_task(dispatch_sends(worker, stop, budget=budget, executor_factory=lambda: second))
        try:
            await asyncio.wait_for(close_idle.wait(), 4)
            assert calls == [first, second]
            second.close_session.assert_not_awaited()
        finally:
            stop.set()
            finish.set()
            await asyncio.wait_for(task, 3)
        second.close_session.assert_awaited_once()

    asyncio.run(exercise())


def test_load_reduction_never_interrupts_active_sends():
    async def exercise():
        stop, both, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = []
        first, second = AsyncMock(), AsyncMock()

        async def run_once(*, executor):
            seen.append(executor)
            if len(seen) == 2:
                both.set()
            await release.wait()
            return object()

        budget = Mock()
        budget.limit.return_value = 2
        worker = SimpleNamespace(executor=first, run_once=run_once,
                                 settings=SimpleNamespace(worker_concurrency=2, worker_poll_seconds=10))
        task = asyncio.create_task(dispatch_sends(worker, stop, budget=budget, executor_factory=lambda: second))
        try:
            await asyncio.wait_for(both.wait(), 4)
            budget.limit.return_value = 1
            await asyncio.sleep(1.1)
            assert seen == [first, second]
            first.close_session.assert_not_awaited()
            second.close_session.assert_not_awaited()
        finally:
            stop.set()
            release.set()
            await asyncio.wait_for(task, 3)
        first.close_session.assert_awaited_once()
        second.close_session.assert_awaited_once()
    asyncio.run(exercise())


@pytest.mark.parametrize("value", [0, 5])
def test_invalid_maximum_rejected(tmp_path, value):
    from spark_console.config import Settings
    with pytest.raises(ValueError, match="CONCURRENCY"):
        Settings(tmp_path, "sqlite://", tmp_path / "cookie", tmp_path / "session", worker_concurrency=value)
