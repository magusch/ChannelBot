"""Telegram uses one city-aware schedule for beat, health markers and catch-up."""
from datetime import datetime
from types import SimpleNamespace

import fakeredis
import pytest
import pytz

from davai_s_nami_bot import celery_app as ca, celery_tasks as ct
from davai_s_nami_bot.city_context import current_city, use_city

TASK = "davai_s_nami_bot.celery_tasks.collect_telegram_candidates"
BEAT_KEY = "collect-telegram-candidates"


@pytest.fixture
def telegram_config(monkeypatch):
    configs = {
        "spb": {"collect_enabled": False, "channels": ["spb"]},
        "kzn": {"collect_enabled": True, "channels": ["kzn"]},
    }
    monkeypatch.setattr(
        type(ca.settings), "escraper_parameters",
        property(lambda self: {"tg": configs[current_city()]}),
    )
    monkeypatch.setattr(type(ca.settings), "scheduled_cities",
                        lambda self: ["spb", "kzn"])
    return configs


def test_kazan_telegram_beat_and_daily_schedule_match(telegram_config):
    beat = ca.create_celery_app().conf.beat_schedule
    assert BEAT_KEY not in beat
    kzn = beat[f"{BEAT_KEY}:kzn"]
    assert kzn["options"]["headers"] == {"city": "kzn"}
    with use_city("kzn"):
        row, = [r for r in ct._daily_task_schedule() if r[0] == TASK]
    assert row == (TASK, 12, 30, None, {})
    assert kzn["schedule"].hour == {12}
    assert kzn["schedule"].minute == {30}


@pytest.mark.parametrize("cfg", [
    {},
    {"collect_enabled": True},
    {"collect_enabled": True, "channels": []},
    {"enabled": False, "collect_enabled": True, "channels": ["kzn"]},
    {"collect_enabled": False, "channels": ["kzn"]},
])
def test_disabled_or_unconfigured_telegram_not_scheduled(telegram_config, cfg):
    telegram_config["kzn"] = cfg
    with use_city("kzn"):
        assert BEAT_KEY not in ca._city_beat_schedules()
        assert TASK not in {r[0] for r in ct._daily_task_schedule()}


def test_telegram_markers_use_header_city_after_postrun_reset(telegram_config, monkeypatch):
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(ct, "redis_client", redis)
    today = ct.get_msk_today().date()
    task = SimpleNamespace(name=TASK, request=SimpleNamespace(city="kzn"))
    # Simulate marker receivers outside the task context, including postrun
    # after celery_app's leave-city receiver.
    with use_city("spb"):
        ct._mark_daily_task_started(task=task)
        key = ct._daily_marker_key(TASK, today, "kzn")
        assert redis.get(key) == b"started"
        ct._record_daily_task_run(task=task, state="SUCCESS")
        assert redis.get(key) == b"SUCCESS"
        assert redis.get(ct._daily_marker_key(TASK, today, "spb")) is None


def test_telegram_catchup_due_and_idempotent(telegram_config, monkeypatch):
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(ct, "redis_client", redis)
    daily_schedule = ct._daily_task_schedule
    monkeypatch.setattr(ct, "_daily_task_schedule",
                        lambda: [r for r in daily_schedule() if r[0] == TASK])
    sent = []
    monkeypatch.setattr(ct.celery_app, "send_task",
                        lambda name, **kw: sent.append((current_city(), name, kw)))
    tz = pytz.timezone("Europe/Moscow")
    now = tz.localize(datetime(2026, 12, 23, 12, 39))
    monkeypatch.setattr(ct, "get_msk_today", lambda: now)

    with use_city("kzn"):
        assert ct.catch_up_daily_tasks()["queued"] == []
        now = now.replace(minute=40)
        assert ct.catch_up_daily_tasks()["queued"] == [TASK]
        assert ct.catch_up_daily_tasks()["queued"] == []
        assert redis.get(ct._daily_marker_key(TASK, now.date())) == b"catch_up_queued"

    with use_city("spb"):
        assert ct.catch_up_daily_tasks()["queued"] == []
    assert sent == [("kzn", TASK, {"kwargs": {}})]
