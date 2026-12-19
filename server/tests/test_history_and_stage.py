from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from server import main
from server.services import go_collector_client as go


@pytest.fixture
def history(tmp_path, monkeypatch):
    db = main.TrafficDB(tmp_path / "history.db")
    db.start()
    current = datetime(2026, 12, 19, 12, 30)
    monkeypatch.setattr(main, "now", current.timestamp)
    yield db, current
    db.conn.close()


def add(db, when, value, scope="wan", iface="eth0"):
    db.add_minute(int(when.timestamp()), [{"iface": iface, "scope": scope,
                  "rxBytes": value * 2, "txBytes": value, "rxPackets": 1, "txPackets": 2}])


def test_local_calendar_ranges_include_multiple_interfaces_and_late_samples(history):
    db, current = history
    add(db, datetime(2025, 12, 31, 23, 59), 5000)
    add(db, datetime(2026, 1, 1), 1000)
    add(db, datetime(2026, 12, 1), 100)
    add(db, datetime(2026, 12, 14), 10)
    add(db, current.replace(hour=0, minute=2), 2)
    add(db, current, 1)
    add(db, current, 7, "lan")
    for period, expected in [("day", 3), ("week", 13), ("month", 113), ("year", 1113)]:
        value = db.query_history(period)
        assert value["totals"] == {"wan": {"rxBytes": expected * 2, "txBytes": expected},
                                   "lan": {"rxBytes": 14, "txBytes": 7}}
    add(db, current, 5, iface="eth1")
    add(db, current.replace(hour=0, minute=1), 3)
    add(db, current, 4)
    day = db.query_history("invalid")
    assert day["period"] == "day"
    assert [b["label"] for b in day["buckets"]] == ["00:00", "12:00"]
    assert day["buckets"][0]["timestamp"] == current.replace(hour=0, minute=1).timestamp()
    assert day["totals"]["wan"]["txBytes"] == 15
    assert db.query_history("year")["totals"]["wan"]["txBytes"] == 1125


def test_repeated_history_reads_reuse_windows_and_pruning_cannot_reintroduce_data(history):
    db, current = history
    add(db, current - timedelta(days=40), 100)
    add(db, current, 10)
    values = db.query_history("year")
    values["buckets"][0]["wan"]["txBytes"] = 0
    sql = []
    db.conn.set_trace_callback(sql.append)
    assert db.query_history("year")["buckets"][0]["wan"]["txBytes"] == 100
    assert not any("SUM(" in query for query in sql)
    db.prune_old(int((current - timedelta(days=1)).timestamp()))
    assert db.query_history("year")["totals"]["wan"]["txBytes"] == 10
    db.clear_traffic_history()
    assert not db.query_history("year")["buckets"]


def test_history_rollover_uses_new_local_midnight(history, monkeypatch):
    db, current = history
    add(db, current, 10)
    assert db.query_history("day")["buckets"]
    tomorrow = current + timedelta(days=1)
    monkeypatch.setattr(main, "now", tomorrow.timestamp)
    assert db.query_history("day")["buckets"] == []
    add(db, tomorrow, 3)
    assert db.query_history("day")["totals"]["wan"]["txBytes"] == 3


def test_go_overview_and_paused_stage_show_real_totals():
    collector = main.TrafficCollector()
    collector.go_collector_available = True
    collector.stage_started_at = None
    collector.stage_paused_at = 100
    collector.stage_accumulated_seconds = 33.5
    data = {"interfaces": {"eth0": {"scopes": {}}}, "stage": {"active": False, "startedAt": 60,
            "interfaces": {"eth0": {"wan": {"txBytes": 11}}, "eth1": {"wan": {"txBytes": 20}, "lan": {"rxBytes": 9}}}}}
    with patch.object(main, "go_snapshot", return_value=data):
        summary = collector.api_overview()["stageSummary"]
    assert summary["wan"]["txBytes"] == 31
    assert summary["lan"]["rxBytes"] == 9
    assert summary["paused"] and not summary["active"]
    assert summary["durationSeconds"] == 33


def test_go_stage_resume_and_reset_send_distinct_commands():
    collector = main.TrafficCollector()
    collector.go_collector_available = True
    with patch.object(collector, "api_snapshot", return_value={}), patch.object(
        go, "_post", return_value={"ok": True}
    ) as post, patch.object(main, "AUTO_START_STAGE", False):
        collector.resume_stage()
        post.assert_called_with("/api/stage/resume")
        collector.reset_stage()
        post.assert_called_with("/api/stage/reset?active=false")
        assert not collector.stage_started_at


def test_unavailable_go_cannot_acknowledge_stage_action():
    collector = main.TrafficCollector()
    collector.go_collector_available = True
    collector.stage_started_at = 123
    with patch.object(go, "_post", return_value=None), patch.object(collector, "api_snapshot", return_value={}):
        with pytest.raises(main.HTTPException) as exc:
            collector.stop_stage()
    assert exc.value.status_code == 503
    assert collector.stage_started_at == 123
