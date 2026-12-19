"""Executor reads reuse timed-out work without private Recorder tasks."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.plenitude_panels import recovery_statistics


def test_read_timeout_shields_and_reuses_inflight_executor_job():
    async def run():
        future = asyncio.get_running_loop().create_future()
        instance = SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda *_: future))
        hass = SimpleNamespace(data={})
        job = lambda *_: None
        # async executor mock awaits its side effect's future only in HA; use an
        # explicit coroutine here to model a slow executor.
        async def execute(*_):
            return await future
        instance.async_add_executor_job.side_effect = execute
        with patch.object(recovery_statistics, "get_instance", return_value=instance), patch.object(
            recovery_statistics, "_RECORDER_TIMEOUT", .001,
        ):
            for _ in range(2):
                with pytest.raises(recovery_statistics.RecorderTimeoutError):
                    await recovery_statistics.async_recorder_job(hass, job, "entry")
            instance.async_add_executor_job.assert_awaited_once()
            assert not future.cancelled()
            future.set_result(42)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not hass.data[recovery_statistics._READ_JOBS]
    asyncio.run(run())


@pytest.fixture
def queue():
    from custom_components.plenitude_panels.recovery import ProductionRecovery

    hass = SimpleNamespace(config=SimpleNamespace(components={"recorder"}), data={})
    entry = SimpleNamespace(entry_id="entry", data={"account_id": "account", "supply_id": "supply"})
    with patch("custom_components.plenitude_panels.recovery.Store"):
        recovery = ProductionRecovery(hass, entry, None)
    recovery.store = SimpleNamespace(async_save=AsyncMock())
    recovery.entities = {panel: f"sensor.{panel}" for panel in "abcdef"}
    with patch.object(recovery_statistics, "async_move_recovery", return_value=True) as move:
        yield recovery, move


def correction(panel, *targets):
    record = {"panel": panel, "day": "2026-10-31", "target": 90}
    if targets:
        record["statistics_journal"] = {"steps": [{"entity": entity} for entity in targets]}
    return record


def test_backup_manager_defers_automatic_work_only_while_creating(queue):
    from homeassistant.components import backup
    from homeassistant.components.backup.manager import BackupManager, CreateBackupEvent, CreateBackupState, IdleEvent

    async def run():
        recovery, move = queue
        hass = recovery.hass
        hass.config.components.add("backup")
        with patch("homeassistant.components.backup.manager.BackupStore"):
            manager = BackupManager(hass, None)
        hass.data[backup.DATA_MANAGER] = manager
        manager.async_on_backup_event(CreateBackupEvent(state=CreateBackupState.IN_PROGRESS, reason=None, stage=None))
        pending = recovery.state["pending"] = [correction("a")]
        await recovery.async_correct_statistics()
        move.assert_not_awaited()
        assert len(pending) == 1
        manager.async_on_backup_event(IdleEvent())
        await recovery.async_correct_statistics()
        move.assert_awaited_once()
        assert not pending
        del hass.data[backup.DATA_MANAGER]
        pending.append(correction("b"))
        await recovery.async_correct_statistics()
        assert move.await_count == 2 and not pending
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["applied", "undone", "failed", "future"])
def test_manual_checkpoint_phase(queue, phase):
    from custom_components.plenitude_panels import manual_repair

    async def run():
        recovery, move = queue
        recovery.state["repair_backup"] = {"phase": phase, "plan": {"journal": {"steps": []}}}
        recovery.state["pending"] = [correction("a")]
        with patch.object(manual_repair, "async_reconcile_journal", wraps=manual_repair.async_reconcile_journal) as check:
            await recovery.async_correct_statistics()
            if phase == "future":
                move.assert_not_awaited()
            else:
                check.assert_not_awaited()
                move.assert_awaited_once()
        assert recovery.state["repair_backup"]["phase"] == phase
    asyncio.run(run())


def test_timeout_stops_the_pass_and_resumes_after_reserved_targets(queue):
    async def run():
        recovery, move = queue
        head = correction("a", "sensor.b")
        pending = recovery.state["pending"] = [head, correction("b"), correction("c")]
        move.side_effect = [recovery_statistics.RecorderTimeoutError, True, False]
        await recovery.async_correct_statistics()
        assert [call.args[2] for call in move.await_args_list] == ["sensor.a"]
        assert len(pending) == 3
        await recovery.async_correct_statistics()
        assert [record["panel"] for record in pending] == ["a", "b"]
        assert move.await_args.args[2] == "sensor.c"
        recovery.store.async_save.assert_awaited_once()
    asyncio.run(run())


def test_missing_sensor_still_reserves_overlapping_journals(queue):
    async def run():
        recovery, move = queue
        del recovery.entities["a"]
        head = correction("a", "sensor.b")
        other = correction("c", "sensor.b", "sensor.d")
        pending = recovery.state["pending"] = [head, correction("b"), other, correction("d"), correction("e")]
        await recovery.async_correct_statistics()
        assert [call.args[2] for call in move.await_args_list] == ["sensor.e"]
        assert [record["panel"] for record in pending] == ["a", "b", "c", "d"]
    asyncio.run(run())


def test_new_journal_reserves_target_even_after_failure(queue):
    async def run():
        recovery, move = queue
        pending = recovery.state["pending"] = [correction(panel) for panel in "abc"]
        recovery.entities["b"] = "sensor.a"

        async def execute(hass, entry_id, entity, record, owner):
            if record["panel"] == "a":
                record["statistics_journal"] = {"steps": [{"entity": entity}]}
                raise OSError
            return True

        move.side_effect = execute
        await recovery.async_correct_statistics()
        assert [record["panel"] for record in pending] == ["a", "b"]
    asyncio.run(run())


@pytest.mark.parametrize("targets", [[], [{}], [{"entity": " "}]])
def test_unknown_journal_target_stays_pending_and_reserves_all(queue, targets):
    async def run():
        recovery, move = queue
        unknown = correction("a")
        unknown["statistics_journal"] = {"steps": targets}
        recovery.state["pending"] = [unknown, correction("b")]
        await recovery.async_correct_statistics()
        assert len(recovery.state["pending"]) == 2
        move.assert_not_awaited()
    asyncio.run(run())


def test_repeated_timeouts_return_to_head_despite_appends(queue):
    async def run():
        recovery, move = queue
        pending = recovery.state["pending"] = [correction("a"), correction("b")]
        move.side_effect = recovery_statistics.RecorderTimeoutError
        for panel in "cde":
            await recovery.async_correct_statistics()
            pending.append(correction(panel))
        assert [call.args[2] for call in move.await_args_list] == ["sensor.a", "sensor.b", "sensor.a"]
        assert [record["panel"] for record in pending] == list("abcde")
    asyncio.run(run())


@pytest.mark.parametrize("elapsed", [5, 6])
def test_slow_record_finishes_before_deferring_the_next(queue, elapsed):
    async def run():
        recovery, move = queue
        pending = recovery.state["pending"] = [correction("a"), correction("b")]
        with patch("custom_components.plenitude_panels.recovery.monotonic", return_value=0) as clock:
            async def execute(*args):
                clock.return_value += elapsed
                return True

            move.side_effect = execute
            await recovery.async_correct_statistics()
            assert pending == [correction("b")]
            recovery.store.async_save.assert_awaited_once()
            await recovery.async_correct_statistics()
            assert not pending
    asyncio.run(run())
