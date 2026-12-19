"""Allocation and hourly recovery using real HA public Recorder operations."""

import asyncio
import json
import threading
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from homeassistant.components.recorder.db_schema import (
    SCHEMA_VERSION, Base, StateAttributes, States, StatesMeta,
    Statistics, StatisticsMeta, StatisticsShortTerm,
)
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.table_managers.statistics_meta import StatisticsMetaManager
from homeassistant.components.recorder.table_managers.states_meta import StatesMetaManager
from homeassistant.components.recorder.statistics import import_statistics, adjust_statistics
from homeassistant.util import dt as dt_util

from custom_components.plenitude_panels.sensor import PlenitudePanelSensor, PlenitudeTotalProductionSensor
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from panel_session import DATA, DETAILS, PRODUCTION, response, runtime, start_entry
from custom_components.plenitude_panels.api import PlenitudeApi, PlenitudeAuthError, PlenitudeSessionRejectedError
from custom_components.plenitude_panels.config_flow import _entry_data, _schema
from custom_components.plenitude_panels.recovery import (
    ProductionRecovery, aggregate_intervals, day_bounds, number, reconstruct,
)
from custom_components.plenitude_panels.recovery_statistics import (
    async_move_recovery, recovery_plan,
)

ROME = ZoneInfo("Europe/Rome")
DAY = date(2026, 10, 31)
START, END = day_bounds(DAY, ROME)
QUARTER = START + 12 * 3600


@pytest.fixture(autouse=True)
def local_timezone():
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ROME)
    yield
    dt_util.set_default_time_zone(previous)


def samples(values):
    return {str((QUARTER + offset) // 300): dict(values) for offset in (0, 300, 600)}


def payload(day=DAY, aware=False):
    start, end = day_bounds(day, ROME)
    return {"measureUnit": "Wh", "energyProducedConsumed": [
        {"energyProduced": "1,71", "timeUnit": datetime.fromtimestamp(stamp, ROME).isoformat()
         if aware else datetime.fromtimestamp(stamp, ROME).replace(tzinfo=None).isoformat()}
        for stamp in range(start, end, 900)]}


def test_weighted_residual_and_equal_fallback():
    result = reconstruct(samples({"a": 100 / 3, "b": 0, "c": 0}),
                         {"a": 400, "b": 400, "c": 600}, {QUARTER: 350})
    assert result == {"b": {QUARTER: 100}, "c": {QUARTER: 150}}
    result = reconstruct(samples({"a": None, "b": 0}), {"a": None, "b": 600}, {QUARTER: 300})
    assert result == {"a": {QUARTER: 150}, "b": {QUARTER: 150}}
    assert reconstruct(samples({"a": 10, "b": 0}), {"a": 400, "b": 600}, {QUARTER: 20}) == {}


@pytest.mark.parametrize("case", ["window", "healthy_value", "inventory"])
def test_incomplete_healthy_data_defers(case):
    live = samples({"a": 10, "b": 0})
    first = str(QUARTER // 300)
    if case == "window":
        del live[first]
    elif case == "healthy_value":
        live[first]["a"] = None
    else:
        del live[first]["b"]
    with pytest.raises(ValueError):
        reconstruct(live, {"a": 400, "b": 600}, {QUARTER: 90})


def test_positive_reading_excludes_panel():
    live = samples({"a": 10, "b": 0})
    live[str((QUARTER + 900) // 300)] = {"a": 0, "b": 1}
    assert reconstruct(live, {"a": 400, "b": 600}, {QUARTER: 90}) == {}


def test_units_numbers_and_configuration():
    assert aggregate_intervals(payload(), DAY, ROME)[START] == 1.71
    data = payload()
    data["measureUnit"] = "kWh"
    assert aggregate_intervals(data, DAY, ROME)[START] == 1710
    assert number("1.234,56") == 1234.56
    assert all(number(v) is None for v in (None, "nan", "inf", -1, "-0,1"))
    settings = {"cookie": "cookie", "account_id": "account", "supply_id": "supply"}
    assert _schema()(settings)["recovery_enabled"] is True
    assert _entry_data({**settings, "pod": " it012345 ", "recovery_enabled": False})["pod"] == "IT012345"


@pytest.mark.parametrize("day,count", [(DAY, 96), (date(2026, 3, 29), 92), (date(2026, 10, 25), 100)])
def test_dst_days(day, count):
    assert len(aggregate_intervals(payload(day, aware=True), day, ROME)) == count


def test_ambiguous_incomplete_duplicate_aggregate():
    with pytest.raises(ValueError, match="ambiguous"):
        aggregate_intervals(payload(date(2026, 10, 25)), date(2026, 10, 25), ROME)
    data = payload()
    data["energyProducedConsumed"].pop()
    with pytest.raises(ValueError, match="incomplete"):
        aggregate_intervals(data, DAY, ROME)
    data = payload()
    data["energyProducedConsumed"][-1] = data["energyProducedConsumed"][0]
    with pytest.raises(ValueError, match="duplicate"):
        aggregate_intervals(data, DAY, ROME)


def test_request_reauth_and_pod():
    async def run():
        api = PlenitudeApi(None, "cookie", "account", "supply")
        api._json_request = AsyncMock(side_effect=[PlenitudeAuthError(), payload()])
        api.async_initialize_session = AsyncMock()
        await api.async_fetch_daily_production("IT012345", DAY)
        api.async_initialize_session.assert_awaited_once()
        assert "/accounts/account/pod/IT012345/productions-consumes" in api._json_request.call_args.args[1]
    asyncio.run(run())


@pytest.fixture
def recorder():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    instance = SimpleNamespace(
        get_session=factory, thread_id=threading.get_ident(), schema_version=SCHEMA_VERSION,
        max_bind_vars=999,
    )
    instance.hass = type("RecorderHass", (), {})()
    instance.hass.data = {"recorder_instance": instance}
    instance.hass.states = SimpleNamespace(get=lambda entity_id: None)
    instance.hass.config = SimpleNamespace(components={"recorder"})
    instance.database_engine = SimpleNamespace(optimizer=SimpleNamespace(slow_dependent_subquery=False))
    instance.statistics_meta_manager = StatisticsMetaManager(instance)
    instance.states_meta_manager = StatesMetaManager(instance)
    instance.states_meta_manager.active = True
    instance.states_manager = SimpleNamespace(oldest_ts=START - 86400)
    instance.recorder_and_worker_thread_ids = {threading.get_ident()}
    instance.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    instance.async_block_till_done = AsyncMock()
    instance.async_import_statistics = lambda meta, rows, table: import_statistics(instance, meta, rows, table)
    instance.adjustments = []

    def adjust(entity, start, delta, unit):
        instance.adjustments.append((entity, start, delta, unit))
        adjust_statistics(instance, entity, start, delta, unit)

    instance.async_adjust_statistics = adjust
    with factory.begin() as session:
        meta = {"statistic_id": "sensor.panel_total", "source": "recorder", "name": None,
                "unit_of_measurement": "Wh", "has_sum": True, "mean_type": StatisticMeanType.NONE}
        if hasattr(StatisticsMeta, "unit_class"):
            meta["unit_class"] = "energy"
        _, metadata_id = instance.statistics_meta_manager.update_or_add(session, meta, {})
        session.add(StatesMeta(metadata_id=1, entity_id="sensor.panel_total"))
        for identifier, recovered in ((1, 0), (2, 90)):
            session.add(StateAttributes(attributes_id=identifier, shared_attrs=json.dumps({
                "recovered_energy_wh": recovered, "unit_of_measurement": "Wh",
            })))
        session.add(States(metadata_id=1, attributes_id=1, state="10", last_updated_ts=END + 3000,
                           last_changed_ts=END + 3000))
        session.add(States(metadata_id=1, attributes_id=2, state="100", last_updated_ts=END + 3601,
                           last_changed_ts=END + 3601))
        for table, duration in ((StatisticsShortTerm, 300), (Statistics, 3600)):
            for stamp in range(START - duration, END + 7200, duration):
                session.add(table.from_stats(metadata_id, {
                    "start": datetime.fromtimestamp(stamp, UTC),
                    "state": 100 if stamp >= END + 3600 else 10,
                    "sum": 100 if stamp >= END + 3600 else 10,
                }, 1))
    yield instance
    engine.dispose()


def values(instance, table=Statistics):
    with instance.get_session() as session:
        return {row.start_ts: row.sum for row in session.query(table).filter_by(metadata_id=1)}


def record():
    return {"panel": "a", "day": DAY.isoformat(), "created": END + 3600,
            "target": 90, "intervals": {str(QUARTER): 90}, "day_bounds": [START, END]}


def owner(instance, pending=()):
    return SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry", data={"account_id": "account", "supply_id": "supply", "pod": "POD"}),
        state={"pending": list(pending), "allocations": {}, "totals": {}, "days": {}},
        store=SimpleNamespace(async_save=AsyncMock()),
    )


def test_hourly_recovery_preserves_short_and_final_sum_and_retries(recorder):
    async def run():
        pending = record()
        recovery = owner(recorder, [pending])
        short = values(recorder, StatisticsShortTerm)
        before = values(recorder)
        assert await async_move_recovery(recorder.hass, "entry", "sensor.panel_total", pending, recovery)
        after = values(recorder)
        assert after[QUARTER] == before[QUARTER] + 90
        assert after[END + 3600] == before[END + 3600]
        assert values(recorder, StatisticsShortTerm) == short
        assert await async_move_recovery(recorder.hass, "entry", "sensor.panel_total", pending, recovery)
        assert values(recorder) == after
        assert not recorder.adjustments
    asyncio.run(run())


def test_first_baseline_and_uncompiled_hour_defer(recorder):
    with recorder.get_session() as session:
        session.query(StatisticsShortTerm).filter(StatisticsShortTerm.start_ts < END + 3600).delete()
        session.commit()
    assert recovery_plan(recorder, "sensor.panel_total", record()) is None


def test_purged_pre_recovery_raw_state_cannot_turn_later_live_increase_into_recovery(recorder):
    with recorder.get_session() as session:
        session.query(States).filter_by(attributes_id=1).delete()
        session.commit()
    assert recovery_plan(recorder, "sensor.panel_total", record()) is None


def test_public_history_keeps_attribute_only_samples_and_never_fills_gaps(recorder):
    from custom_components.plenitude_panels.recovery_history import read_history

    with recorder.get_session() as session:
        for index, (stamp, value, sample) in enumerate([
            (QUARTER - 300, 0, QUARTER // 300),
            (QUARTER, 0, QUARTER // 300 + 1),
            (QUARTER + 300, 10, QUARTER // 300 + 2),
            (QUARTER + 900, 20, QUARTER // 300 + 4),
        ], 3):
            session.add(StateAttributes(attributes_id=index, shared_attrs=json.dumps({
                "unit_of_measurement": "Wh", "last_sample_id": sample,
                "recovered_energy_wh": 0, "power": 400,
            })))
            session.add(States(metadata_id=1, attributes_id=index, state=str(value),
                               last_updated_ts=stamp, last_changed_ts=QUARTER - 300))
        session.commit()
    history = read_history(recorder, "entry", {"a": "sensor.panel_total"}, DAY, ROME)
    assert history["samples"][str(QUARTER // 300)] == {"a": 0}
    assert history["samples"][str(QUARTER // 300 + 1)] == {"a": 10}
    assert str(QUARTER // 300 + 3) not in history["samples"]
    assert history["powers"] == {"a": 400}


def test_stored_statistic_units_ignore_frontend_display_conversion(recorder):
    from homeassistant.core import State
    from custom_components.plenitude_panels.recovery_statistics import read_series

    recorder.hass.states.get = lambda _: State("sensor.panel_total", ".1", {"unit_of_measurement": "kWh"})
    assert read_series(recorder, "sensor.panel_total", END + 3600)[0]["sum"] == 100


def test_runtime_modules_do_not_import_private_recorder_schema_or_tasks():
    from pathlib import Path

    root = Path(__file__).parents[1] / "custom_components" / "plenitude_panels"
    for path in root.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "recorder.db_schema" not in text, path
        assert "recorder.tasks" not in text, path
        assert "session.query(" not in text, path


def test_legacy_audit_read_only_prevents_recovery_replay(recorder):
    from hashlib import sha256

    async def run():
        pending = record()
        digest = sha256(b"entry:a").hexdigest()[:32]
        with recorder.get_session() as session:
            meta = {"statistic_id": f"plenitude_panels:recovery_audit_{digest}", "source": "plenitude_panels",
                    "name": None, "unit_of_measurement": "Wh", "has_sum": False, "mean_type": StatisticMeanType.NONE}
            if hasattr(StatisticsMeta, "unit_class"):
                meta["unit_class"] = "energy"
            _, identifier = recorder.statistics_meta_manager.update_or_add(session, meta, {})
            session.add(Statistics.from_stats(identifier, {
                "start": datetime.combine(DAY, datetime.min.time(), UTC), "state": 90,
            }, 1))
            session.commit()
        before = values(recorder)
        assert await async_move_recovery(recorder.hass, "entry", "sensor.panel_total", pending, owner(recorder, [pending]))
        assert values(recorder) == before
        assert "statistics_journal" not in pending
    asyncio.run(run())


def test_persistent_allocation_failure_rolls_back_and_disabled_recovery_keeps_total():
    async def run():
        with patch("custom_components.plenitude_panels.recovery.Store"):
            recovery = ProductionRecovery(None, SimpleNamespace(entry_id="entry", data={
                "account_id": "account", "supply_id": "supply", "recovery_enabled": False,
            }), None)
        recovery.store = SimpleNamespace(async_save=AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await recovery.async_allocate(DAY.isoformat(), {"a": {QUARTER: 90}}, datetime.now(UTC))
        assert recovery.total("a") == 0
        recovery.store.async_save.side_effect = None
        await recovery.async_allocate(DAY.isoformat(), {"a": {QUARTER: 90}}, datetime.now(UTC))
        assert recovery.total("a") == 90
        assert len(recovery.state["pending"]) == 1
    asyncio.run(run())


def test_live_five_minute_sampling_midnight_and_durable_recovery_replay():
    async def run():
        saved = {}

        class MemoryStore:
            def __init__(self, *_):
                pass

            async def async_load(self):
                return json.loads(json.dumps(saved)) if saved else None

            async def async_save(self, value):
                saved.clear()
                saved.update(json.loads(json.dumps(value)))

        entry = SimpleNamespace(entry_id="entry", data={
            "account_id": "account", "supply_id": "supply", "pod": "POD",
        })
        data = payload()
        for row in data["energyProducedConsumed"]:
            row["energyProduced"] = "0,00"
        data["energyProducedConsumed"][48]["energyProduced"] = "90,00"
        api = SimpleNamespace(async_fetch_daily_production=AsyncMock(return_value=data))
        with patch("custom_components.plenitude_panels.recovery.Store", MemoryStore):
            recovery = ProductionRecovery(None, entry, api)
            recovery.state["days"][DAY.isoformat()] = {
                "samples": samples({"a": 10, "b": 0}), "powers": {"a": 400, "b": 600}, "done": False,
            }
            now = datetime(2026, 11, 1, 12, tzinfo=UTC)
            panels = [{"identifier": "a", "power": 400, "instantProductionWh": 120},
                      {"identifier": "b", "power": 600, "instantProductionWh": 0}]
            await recovery.async_sample(panels, int(now.timestamp() // 300), now)
            restored = ProductionRecovery(None, entry, api)
            await restored.async_load()
            await restored.async_sample(panels, int(now.timestamp() // 300), now)
            assert restored.total("b") == 60
            assert len(restored.state["pending"]) == 1
            api.async_fetch_daily_production.assert_awaited_once()
            entry.data["recovery_enabled"] = False
            restored._last_attempt = None
            api.async_fetch_daily_production.reset_mock()
            midnight = datetime(2026, 11, 2, tzinfo=ROME)
            await restored.async_sample(panels, int(midnight.timestamp() // 300), midnight)
            assert str(int(midnight.timestamp() // 300) - 1) in restored.state["days"]["2026-11-01"]["samples"]
            assert "2026-11-02" not in restored.state["days"]
            api.async_fetch_daily_production.assert_not_awaited()
            assert restored.status == "disabled"
            assert restored.total("b") == 60
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["async_analyze_recovery", "async_analyze_statistics"])
@pytest.mark.parametrize("refusal", [True, False])
def test_manual_analysis_isolated_from_scheduled_refusals(operation, refusal):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, _):
            coordinator = await start_entry(hass, entry, session)
            coordinator._unresolved_refusals = 0 if refusal else 2
            hass.config.components = {"recorder"}
            session.request.side_effect = None
            session.request.return_value = (
                response("timeout", 406, ["GAESA=rejected"]) if refusal else
                response({"measureUnit": "Wh", "energyProducedConsumed": []}, cookies=["GAESA=manual"])
            )
            with pytest.raises(PlenitudeSessionRejectedError if refusal else ValueError):
                await getattr(coordinator, operation)(date(2020, 1, 1))
            assert coordinator._unresolved_refusals == (0 if refusal else 2)
            assert session.request.call_count == 1
            session.get.assert_not_called()
            assert entry.data["cookie"] == (DATA["cookie"] if refusal else "GAESA=manual")
    asyncio.run(run())


@pytest.mark.parametrize("identifier", ["1", 1])
def test_panel_energy_round_trip(identifier):
    from custom_components.plenitude_panels import async_setup_entry, number as controls, sensor, switch
    from custom_components.plenitude_panels.manual_recovery import automatic_plan

    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            details = {"panels": [{"identifier": key, "power": 0.4} for key in (identifier, "B")]}
            readings = [{"identifier": identifier, "instantProductionWh": 120},
                        {"identifier": "B", "instantProductionWh": 0}]
            clock.now.return_value = datetime.fromtimestamp(QUARTER + 300, UTC)
            session.request.side_effect = [response(details), response(readings)]
            assert await async_setup_entry(hass, entry)
            assert session.request.call_args.kwargs["json"][0]["identifier"] == identifier
            coordinator = hass.data["plenitude_panels"][entry.entry_id]
            coordinator._schedule_refresh = Mock()
            entities = []
            for platform in (sensor, controls, switch):
                await platform.async_setup_entry(hass, entry, entities.extend)
            coordinator.async_update_listeners()
            assert len(entities) == 12
            await coordinator.production_limits.async_update("1", maximum_w=250)
            for key in ("1", "B"):
                identity = f"{entry.unique_id}_{key}"
                assert {e.unique_id for e in entities if e.device_info["identifiers"] == {
                    ("plenitude_panels", identity)
                }} == {f"{identity}_{suffix}" for suffix in (
                    "average_power_5_min", "production_5_min", "total_production", "irradiance",
                    "production_maximum", "production_limit")}
            total = next(e for e in entities if e.unique_id == "test_1_total_production")
            for expected in (10, 20, 30):
                total._add_current_sample()
                total._add_current_sample()
                assert total.native_value == expected
                if expected < 30:
                    clock.now.return_value += timedelta(minutes=5)
                    session.request.side_effect = [response(details), response(readings)]
                    await coordinator.async_refresh()
            recovery = coordinator.recovery
            assert recovery.state["days"][DAY.isoformat()]["samples"] == samples({"1": 10, "B": 0})
            data = payload()
            for i, row in enumerate(data["energyProducedConsumed"]):
                row["energyProduced"] = 90 if i == 48 else 0
            tomorrow = clock.now.return_value = datetime.fromtimestamp(END + 3600, UTC)
            session.request.side_effect = [response(details), response(readings), response(data)]
            await coordinator.async_refresh()
            assert coordinator.last_update_success
            session.request.reset_mock()
            for obj in (coordinator.recovery, coordinator.production_limits):
                saved = json.loads(json.dumps(obj.store.async_save.call_args.args[0]))
                obj.store.async_load.return_value = saved
            session.request.side_effect = [response(details), response(readings), response(data)]
            assert await async_setup_entry(hass, entry)
            restored = hass.data["plenitude_panels"][entry.entry_id]
            assert restored.production_limits.panels == coordinator.production_limits.panels
            assert restored.recovery.state["totals"] == {"B": 60}
            assert len(restored.recovery.state["pending"]) == 1
            assert session.request.call_count == 2
            with patch.object(dt_util, "now", return_value=tomorrow):
                analysis = await restored.async_analyze_recovery(DAY)
            assert analysis["known"] == 30
            assert automatic_plan(analysis)["allocation"] == {}
    asyncio.run(run())


def test_numeric_pending_history_sensor_and_queue(recorder):
    from custom_components.plenitude_panels.recovery_history import read_history

    async def run():
        pending = {**record(), "panel": 1}
        entities = {"1": "sensor.panel_total"}
        history = read_history(recorder, "entry", entities, date(2026, 11, 1), ROME, pending=[pending])
        assert history["uncertain_panels"] == {"1"}
        entry = owner(recorder).entry
        entry.unique_id = "home"
        with patch("custom_components.plenitude_panels.recovery.Store"):
            recovery = ProductionRecovery(recorder.hass, entry, None)
        recovery.store = SimpleNamespace(async_save=AsyncMock())
        recovery.entities = entities
        recovery.state["pending"] = [pending]
        coordinator = SimpleNamespace(data={"1": {}}, recovery=recovery)
        sensor = PlenitudeTotalProductionSensor(coordinator, entry, "1")
        assert sensor.extra_state_attributes["recovery_pending_statistics"] == 1
        await recovery.async_correct_statistics()
        assert sensor.extra_state_attributes["recovery_pending_statistics"] == 0
        assert values(recorder)[END + 3600] == 100
    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "missing", "empty", "zero", "invalid", "duplicate", "misaligned", "unit",
    "outside", "bad_time", "ambiguous", "nanosecond", "comma_fraction",
])
def test_daily_validation_before_session_update(case):
    from custom_components.plenitude_panels.api import PlenitudeApiError

    async def run():
        session = Mock()
        day = date(2026, 10, 25) if case == "ambiguous" else DAY
        data = payload(day)
        rows = data["energyProducedConsumed"]
        if case == "missing":
            rows.pop()
            rows[0]["timeUnit"] += ".000"
        elif case == "empty":
            rows.clear()
        elif case == "outside":
            rows[0]["timeUnit"] = "2026-11-01T00:00:00"
        elif case == "bad_time":
            rows[0]["timeUnit"] = "invalid"
        elif case == "zero":
            for row in rows:
                row["energyProduced"] = 0
        elif case == "invalid":
            rows[0]["energyProduced"] = "invalid"
        elif case == "duplicate":
            rows[0] = rows[1]
        elif case == "nanosecond":
            rows[0]["timeUnit"] += ".000000001"
        elif case == "comma_fraction":
            rows[0]["timeUnit"] += ",0000001"
        elif case == "misaligned":
            rows[0]["timeUnit"] += ".500"
        elif case == "unit":
            data["measureUnit"] = "W"
        session.request.return_value = response(data, cookies=["GAESA=new"])
        api = PlenitudeApi(session, "GAESA=old", "a", "s")
        if case not in ("missing", "empty", "zero"):
            with pytest.raises(PlenitudeApiError):
                await api.async_fetch_daily_production("POD", day)
            assert not api.session_changed
            return
        entry = owner(None).entry
        with patch("custom_components.plenitude_panels.recovery.Store"):
            recovery = ProductionRecovery(None, entry, api)
        recovery.store = SimpleNamespace(async_save=AsyncMock())
        recovery.store.async_load = AsyncMock(side_effect=lambda: recovery.store.async_save.call_args.args[0])
        recovery.state["days"][DAY.isoformat()] = {
            "samples": samples({"a": 0}), "powers": {"a": 400}, "done": False}
        await recovery.async_sample([], END // 300 + 2, datetime.fromtimestamp(END + 600, UTC))
        assert api.session_changed
        assert not recovery.state["pending"]
        assert not recovery.state["days"][DAY.isoformat()]["done"]
        assert recovery.status == ("waiting_for_aggregate" if case == "zero" else "waiting_for_complete_data")
    asyncio.run(run())


def sample_store(hass, tmp_path):
    from homeassistant.helpers.storage import Store

    hass.config.config_dir = str(tmp_path)
    hass.config.path.side_effect = lambda folder, key: str(tmp_path / key)
    hass.loop = asyncio.get_running_loop()
    hass.async_add_executor_job = asyncio.to_thread
    return Store(hass, 1, "test-recovery")


def fail_next_write(hass):
    from homeassistant.util.file import WriteError

    async def fail_once(func, *args):
        hass.async_add_executor_job = asyncio.to_thread
        raise WriteError("simulated write failure")

    hass.async_add_executor_job = fail_once


def test_unconfirmed_write_never_publishes_or_leaks_into_next_save(tmp_path):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            recovery = coordinator.recovery
            recovery.store = sample_store(hass, tmp_path)
            previous = coordinator.sample_id
            clock.now.return_value += timedelta(minutes=5)
            await recovery.store.async_save(recovery.state)

            fail_next_write(hass)
            session.request.side_effect = [response(DETAILS), response(PRODUCTION)]
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
            assert coordinator.sample_id == previous
            assert recovery.state == await recovery.store.async_load()
            clock.now.return_value += timedelta(minutes=5)
            session.request.side_effect = [response(DETAILS), response(PRODUCTION)]
            await coordinator._async_update_data()
            restored = ProductionRecovery(hass, entry, coordinator.api)
            restored.store = sample_store(hass, tmp_path)
            await restored.async_load()
            assert str(previous) not in restored.state["days"]["2026-11-03"]["samples"]
    asyncio.run(run())


@pytest.mark.parametrize("midnight", [True, False])
def test_unconfirmed_automatic_allocation_keeps_live_and_ledger_consistent(tmp_path, midnight):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            recovery = coordinator.recovery
            recovery.store = sample_store(hass, tmp_path)
            now = datetime.fromtimestamp(END if midnight else END + 300, UTC)
            last = END // 300 - 1
            date_key = DAY.isoformat()
            recovery.state["days"] = {date_key: {
                "done": False, "powers": {"a": 0.4},
                "samples": {str(last - i): {"a": 0} for i in range(1 if midnight else 0, 3)},
            }}
            await recovery.store.async_save(recovery.state)
            data = payload()
            for row in data["energyProducedConsumed"]:
                row["energyProduced"] = 0
            data["energyProducedConsumed"][-1]["energyProduced"] = 90
            session.request.side_effect = [response(data), response(data)]
            panels = [{"identifier": "a", "power": 0.4, "instantProductionWh": 0}]
            recovery._last_attempt = None

            fail_next_write(hass)
            with pytest.raises(OSError):
                await recovery.async_sample(panels, int(now.timestamp()) // 300, now)
            assert recovery.state == await recovery.store.async_load()
            await recovery.store.async_save(recovery.state)
            saved = await recovery.store.async_load()
            assert not saved["totals"] and not saved["pending"]
            assert not saved["days"][date_key]["done"]
            recovery._last_attempt = None
            await recovery.async_sample(panels, int(now.timestamp()) // 300, now)
            saved = await recovery.store.async_load()
            assert saved["days"][date_key]["done"]
            assert str(last) in saved["days"][date_key]["samples"]
            assert saved["totals"] == {"a": 90} and len(saved["pending"]) == 1
    asyncio.run(run())


def test_failed_window_retains_only_confirmed_readings(tmp_path):
    async def run():
        with runtime() as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            recovery = coordinator.recovery
            recovery.store = sample_store(hass, tmp_path)
            now = clock.now.return_value
            window = coordinator.sample_id
            await recovery.async_sample([{"identifier": "b"}], window, now)
            panels = [{"identifier": "a", "instantProductionWh": 240},
                      {"identifier": "b", "instantProductionWh": 120}]
            await recovery.async_sample(panels, window, now)
            with patch.object(recovery.store, "async_save", side_effect=OSError):
                with pytest.raises(OSError):
                    await recovery.async_sample(panels, window + 1, now + timedelta(minutes=5))
            await recovery.store.async_save(recovery.state)
            day = (await recovery.store.async_load())["days"]["2026-11-03"]
            assert day["samples"] == {str(window - 1): {"a": 10, "b": 10}}
    asyncio.run(run())


def test_shutdown_does_not_queue_an_unconfirmed_window():
    async def run():
        with runtime() as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            hass.is_stopping = True
            recovery = coordinator.recovery
            recovery.store.async_save.reset_mock()
            with pytest.raises(OSError):
                await recovery.async_sample([], coordinator.sample_id + 1, clock.now.return_value)
            recovery.store.async_save.assert_not_awaited()
    asyncio.run(run())


def test_history_refusal_preserves_live_sensor_and_hourly_schedule(tmp_path):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            recovery = coordinator.recovery
            recovery.store = sample_store(hass, tmp_path)
            recovery._last_attempt -= timedelta(minutes=55)
            recovery.state["days"][DAY.isoformat()] = {
                "samples": samples({"a": 10, "b": 0}), "powers": {"a": 400, "b": 600}, "done": False,
            }
            for day in ("2026-11-01", "2026-11-02"):
                recovery.state["days"][day] = {"samples": {}, "powers": {}, "done": False}
            data = payload()
            for row in data["energyProducedConsumed"]:
                row["energyProduced"] = 0
            data["energyProducedConsumed"][48]["energyProduced"] = 90

            sensor = PlenitudeTotalProductionSensor(coordinator, entry, "a")
            sensor.async_write_ha_state = Mock()
            coordinator._schedule_refresh = Mock()
            coordinator.async_add_listener(sensor._handle_coordinator_update)
            coordinator.async_update_listeners()
            assert sensor.native_value == 10
            clock.now.return_value += timedelta(minutes=5)
            session.request.side_effect = [
                response(DETAILS), response(PRODUCTION), response(data),
                response("Request timeout", 406), response("Request timeout", 406),
            ]
            await coordinator.async_refresh()
            assert coordinator.last_update_success and sensor.native_value == 20
            assert coordinator._unresolved_refusals == 1
            assert session.get.call_count == 1 and session.request.call_count == 4
            saved = await recovery.store.async_load()
            assert saved["totals"] == {"b": 60}
            assert saved["days"]["2026-11-03"]["samples"][str(coordinator.sample_id - 1)] == {"a": 10}
            assert not saved["days"]["2026-11-01"]["done"]
            checkpoint = sensor.extra_restore_state_data
            coordinator.async_update_listeners()
            assert sensor.native_value == 20

            restored = ProductionRecovery(hass, entry, coordinator.api)
            restored.store = sample_store(hass, tmp_path)
            await restored.async_load()
            restored_coordinator = SimpleNamespace(
                data=coordinator.data, sample_id=coordinator.sample_id, recovery=restored,
            )
            reloaded = PlenitudeTotalProductionSensor(restored_coordinator, entry, "a")
            reloaded.async_get_last_state = AsyncMock(return_value=None)
            reloaded.async_get_last_extra_data = AsyncMock(return_value=checkpoint)
            with patch.object(PlenitudePanelSensor, "async_added_to_hass", AsyncMock()):
                await reloaded.async_added_to_hass()
            assert reloaded.native_value == 20

            for minutes in (5, 55):
                session.reset_mock()
                clock.now.return_value += timedelta(minutes=minutes)
                empty = response({"measureUnit": "Wh", "energyProducedConsumed": []})
                session.request.side_effect = [response(DETAILS), response(PRODUCTION), empty, empty]
                await coordinator.async_refresh()
                assert coordinator.last_update_success and not coordinator._unresolved_refusals
                if minutes == 5:
                    assert session.request.call_count == 2 and sensor.native_value == 30
                else:
                    assert session.request.call_count == 4
                    assert session.request.call_args_list[2].kwargs["params"]["start-date"].startswith("2026-11-01")
    asyncio.run(run())


@pytest.mark.parametrize("case", ["first_refresh", "repeated", "transport", "save"])
def test_history_refusal_escalation_and_failed_save(case, tmp_path):
    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            coordinator = await start_entry(hass, entry, session)
            recovery = coordinator.recovery
            recovery.state["days"][DAY.isoformat()] = {"done": False}
            if case == "first_refresh":
                coordinator._last_panel_update = None
            elif case == "transport":
                coordinator._unresolved_refusals = 2
                clock.now.return_value += timedelta(hours=1)
                session.request.side_effect = [response(DETAILS), response(PRODUCTION), TimeoutError]
                assert "a" in await coordinator._async_update_data()
                assert coordinator._unresolved_refusals == 2
                assert session.request.call_count == 3
                session.reset_mock()
            previous = coordinator.sample_id
            clock.now.return_value += timedelta(hours=1)
            recovery.store = sample_store(hass, tmp_path)
            if case == "save":
                await recovery.store.async_save(recovery.state)
                fail_next_write(hass)
            session.request.side_effect = [response(DETAILS), response(PRODUCTION), response({}, 406), response({}, 406)]
            if case == "repeated":
                await coordinator._async_update_data()
                assert coordinator._unresolved_refusals == 1
                assert await recovery.store.async_load()
                clock.now.return_value += timedelta(minutes=5)
                session.get.return_value = response("request timeout", 406)
                with pytest.raises(UpdateFailed):
                    await coordinator._async_update_data()
                clock.now.return_value += timedelta(minutes=5)
                with pytest.raises(ConfigEntryAuthFailed):
                    await coordinator._async_update_data()
            else:
                with pytest.raises(UpdateFailed if case == "save" else ConfigEntryAuthFailed):
                    await coordinator._async_update_data()
                assert coordinator.sample_id == previous
                if case == "save":
                    assert coordinator._unresolved_refusals == 1
                    assert recovery.state == await recovery.store.async_load()
                    session.get.return_value = response({}, 406)
                    with pytest.raises(UpdateFailed):
                        await coordinator._async_update_data()
                    clock.now.return_value += timedelta(minutes=5)
                    with pytest.raises(ConfigEntryAuthFailed):
                        await coordinator._async_update_data()
            assert session.get.call_count == (3 if case in ("repeated", "save") else 1)
            assert session.request.call_count == 3
    asyncio.run(run())


def test_auth_refusal_during_setup_cannot_close_a_day_with_unpublished_energy(tmp_path):
    from custom_components.plenitude_panels import async_setup_entry, DOMAIN
    from custom_components.plenitude_panels.total_restore import ProductionCheckpoint

    async def run():
        with runtime(pod="POD") as (hass, entry, session, clock):
            store = sample_store(hass, tmp_path)
            first = QUARTER // 300
            day = DAY.isoformat()
            older = (DAY - timedelta(days=1)).isoformat()
            powers = {"a": 0.4, "b": 0.4}
            await store.async_save({
                "days": {
                    older: {"done": False},
                    day: {"done": False, "powers": powers, "samples": {str(first): {"a": 10, "b": 0}}},
                },
                "totals": {}, "allocations": {}, "last_days": {}, "pending": [],
            })
            details = {"panels": [{"identifier": key, "power": power} for key, power in powers.items()]}
            production = PRODUCTION + [{"identifier": "b", "instantProductionWh": 0}]
            empty = {"measureUnit": "Wh", "energyProducedConsumed": []}
            clock.now.return_value = datetime.fromtimestamp(QUARTER + 600, UTC)
            with patch("custom_components.plenitude_panels.recovery.Store", return_value=store):
                session.request.side_effect = [response(details), response(production), response({}, 406), response({}, 406)]
                with pytest.raises(ConfigEntryAuthFailed):
                    await async_setup_entry(hass, entry)
                assert DOMAIN not in hass.data
                clock.now.return_value += timedelta(minutes=5)
                session.request.side_effect = [response(details), response(production), response(empty)]
                assert await async_setup_entry(hass, entry)
                coordinator = hass.data[DOMAIN][entry.entry_id]
                total = PlenitudeTotalProductionSensor(coordinator, entry, "a")
                total.async_get_last_state = AsyncMock(return_value=None)
                total.async_get_last_extra_data = AsyncMock(return_value=ProductionCheckpoint(10, "Wh", 10, 0, first + 1))
                with patch.object(PlenitudePanelSensor, "async_added_to_hass", AsyncMock()):
                    await total.async_added_to_hass()
                assert total.native_value == 20
                clock.now.return_value += timedelta(days=1)
                data = payload()
                for index, row in enumerate(data["energyProducedConsumed"]):
                    row["energyProduced"] = 90 if index == 48 else 0
                session.request.side_effect = [response(details), response(production), response(empty), response(data)]
                await coordinator._async_update_data()
                saved = await store.async_load()
                assert not saved["days"][day]["done"]
                assert str(first + 1) not in saved["days"][day]["samples"]
                assert not saved["pending"] and not saved["totals"]
    asyncio.run(run())
