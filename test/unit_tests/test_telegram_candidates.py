from datetime import datetime, timezone

import pytest

from davai_s_nami_bot.helper.place_match import PlaceIndex
from davai_s_nami_bot.helper.telegram_candidates import (
    channel_handle,
    mapped_place_fallback,
    review_ids_from_input,
    source_has_start,
)


@pytest.fixture
def index():
    return PlaceIndex.build(
        [(611, "Бар «Ща»", "ул. Щапова, 26Д", None),
         (657, "Бар «Соль»", "ул. Профсоюзная, 22", None)],
        [("бар «соль»", 657)],
    )


def test_canonical_message_url():
    assert channel_handle("https://t.me/s/SchA_Kazan/7582") == "scha_kazan"
    assert channel_handle("https://t.me/scha_kazan/7582?single") == "scha_kazan"
    for url in ("https://t.me.evil/scha_kazan/7582", "https://t.me/+abc",
                "https://t.me/scha_kazan", "https://evil@t.me/scha_kazan/7582"):
        assert channel_handle(url) is None


def test_single_venue_default(index):
    assert mapped_place_fallback(index, {"@SchA_Kazan": 611},
        "https://t.me/scha_kazan/7582", "<p>26 декабря, 21:00. Концерт</p>",
        {"address": "", "title": "Lazy People Night"}, 1) == 611


@pytest.mark.parametrize("address,raw,count,mapping", [
    ("ул. Неизвестная, 9", "Концерт", 1, {"scha_kazan": 611}),
    ("", "Концерт", 2, {"scha_kazan": 611}),
    ("", "Афиша недели", 1, {"scha_kazan": 611}),
    ("", "Где: клуб Фантом", 1, {"scha_kazan": 611}),
    ("", "Концерт в баре «Соль»", 1, {"scha_kazan": 611}),
    ("", "Концерт", 1, {"scha_kazan": 999}),
    ("", "Концерт", 1, {"scha_kazan": True}),
    ("", "Концерт", 1, {}),
    ("", "Концерт", 1, ["scha_kazan"]),
])
def test_fallback_refuses_uncertain_location(index, address, raw, count, mapping):
    assert mapped_place_fallback(index, mapping, "https://t.me/scha_kazan/7582",
        raw, {"address": address, "title": "Lazy People Night"}, count) is None


def test_exact_source_time():
    dt = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
    assert source_has_start("<b>24 декабря</b>, четверг, 21:00", dt)
    assert source_has_start("24.12 — в 21:00", dt)
    assert not source_has_start("24 декабря — концерт", dt)
    assert not source_has_start("24 декабря, 17:00", dt)
    assert not source_has_start("Афиша 24 декабря, 21:00", dt)
    assert not source_has_start("25 декабря, 21:00", dt)
    assert not source_has_start("24 декабря, 21:00, 25 декабря, 19:00", dt)


def test_moderation_suggestion_scope():
    assert review_ids_from_input([99, True, 12, 12, 11, "11", 100],
                                 [{"id": 11}, {"id": 12}]) == [12, 11]


@pytest.mark.parametrize("sample_size", [0, 7])
def test_moderation_catchup_uses_same_sample_size_as_beat(monkeypatch, sample_size):
    from davai_s_nami_bot import celery_app, celery_tasks, city_context
    from davai_s_nami_bot.settings.settings_loader import settings

    monkeypatch.setattr(settings, "auto_moderate_sample_size", sample_size)
    with city_context.use_city("kzn"):
        beat = celery_app._city_beat_schedules()["auto-moderate-mid-score"]["kwargs"]
        catchup = next(row[4] for row in celery_tasks._daily_task_schedule()
                       if row[0].endswith(".auto_moderate_mid_score_events"))
    assert beat == catchup
    assert beat["sample_size"] == sample_size


def test_preview_does_not_approve(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from davai_s_nami_bot import celery_tasks

    monkeypatch.setattr(celery_tasks, "settings", SimpleNamespace(
        escraper_parameters={"tg": {"review_preview_limit": 100}},
    ))
    monkeypatch.setattr(celery_tasks.crud, "auto_reject_low_score_events", Mock(return_value=0))
    shortlist = Mock(return_value=[{"id": 11}, {"id": 12}])
    monkeypatch.setattr(celery_tasks.crud, "get_telegram_review_candidates", shortlist)
    monkeypatch.setattr(celery_tasks, "ai_moderate_events", Mock(return_value=[99, 12, 12]))
    approval = Mock()
    monkeypatch.setattr(celery_tasks, "chain", approval)
    result = celery_tasks.auto_moderate_mid_score_events.run(sample_size=0)
    shortlist.assert_called_once_with(limit=10)
    approval.assert_not_called()
    assert result["telegram_suggested_ids"] == [12]
    assert result["approved_ids"] == []


def test_mapped_place_saved_only_for_correct_city(db_session_fixture, monkeypatch):
    from datetime import timedelta
    from davai_s_nami_bot import crud, city_context
    from davai_s_nami_bot.database.models import EventsNotApproved, Place
    from davai_s_nami_bot.settings.settings_loader import settings

    db = db_session_fixture
    monkeypatch.setattr(settings, "escraper_parameters", {"tg": {
        "channel_place_ids": {"scha_kazan": 611},
    }})
    with city_context.use_city("kzn"):
        db.add(Place(id=611, city_id="kzn", place_name="Бар «Ща»",
                     place_address="ул. Щапова, 26Д", place_url="",
                     place_metro="", place_image=""))
        raw = EventsNotApproved(city_id="kzn", title="raw", event_id="TG-channel-1",
              source="TG", status="new", url="https://t.me/scha_kazan/1",
              ticket_url="", full_text="26 декабря, 21:00. Концерт")
        db.add(raw)
        db.flush()
        starts = datetime.now(timezone.utc) + timedelta(days=2)
        candidate = dict(event_id="TG-" + "a" * 24, title="Концерт", post="",
            ticket_url="", from_date=starts, to_date=starts, address="",
            category="Концерты", price="", price_int=-1)
        assert crud.complete_telegram_post(db, raw.id, [candidate]) == 1
        db.flush()
        saved = db.query(EventsNotApproved).filter_by(event_id=candidate["event_id"]).one()
        assert saved.place_id == 611 and saved.address == "ул. Щапова, 26Д"
        assert saved.status == "new"
        db.add(Place(id=657, city_id="kzn", place_name="Бар «Соль»",
                     place_address="ул. Профсоюзная, 22", place_url="",
                     place_metro="", place_image=""))
        raw_other = EventsNotApproved(city_id="kzn", title="raw", event_id="TG-channel-3",
              source="TG", status="new", url="https://t.me/scha_kazan/3",
              ticket_url="", full_text="26 декабря, 21:00. Концерт")
        db.add(raw_other)
        db.flush()
        specific = {**candidate, "event_id": "TG-" + "c" * 24,
                    "address": "Бар «Соль», ул. Профсоюзная, 22"}
        assert crud.complete_telegram_post(db, raw_other.id, [specific]) == 1
        db.flush()
        saved = db.query(EventsNotApproved).filter_by(event_id=specific["event_id"]).one()
        assert saved.place_id == 657 and saved.address == specific["address"]
    with city_context.use_city("spb"):
        raw = EventsNotApproved(city_id="spb", title="raw", event_id="TG-channel-2",
              source="TG", status="new", url="https://t.me/scha_kazan/2",
              ticket_url="", full_text="26 декабря, 21:00. Концерт")
        db.add(raw)
        db.flush()
        candidate = {**candidate, "event_id": "TG-" + "b" * 24}
        assert crud.complete_telegram_post(db, raw.id, [candidate]) == 1
        db.flush()
        saved = db.query(EventsNotApproved).filter_by(event_id=candidate["event_id"]).one()
        assert saved.place_id is None and saved.address == ""
