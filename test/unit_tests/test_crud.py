# Create a new file: unit_tests/test_crud.py

import json
import pytest
from unittest.mock import MagicMock
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import davai_s_nami_bot.database.database_orm as db_orm
import davai_s_nami_bot.crud as crud_module
from davai_s_nami_bot.crud import get_ready_to_post_events
from davai_s_nami_bot.database.models import Events2Posts, EventsNotApproved, Place, Category
from davai_s_nami_bot.events import Event
from davai_s_nami_bot.pydantic_models import EventRequestParameters

@pytest.fixture
def mock_db_session(monkeypatch):
    mock_session = MagicMock()
    @contextmanager
    def fake_get_db_session():
        yield mock_session

    monkeypatch.setattr(db_orm, 'get_db_session', fake_get_db_session)
    return mock_session

def test_get_ready_to_post_events(mock_db_session, monkeypatch):
    # 1) Настраиваем возвращаемые модели из запроса
    mock_model_instance = MagicMock(spec=Events2Posts)
    mock_db_session.query.return_value.filter.return_value.all.return_value = [mock_model_instance]

    # Arrange: Set up the mock return value
    mock_event_data = {
        'id': 1, 'title': 'Test Event', 'status': 'ReadyToPost',
        'post': 'post', 'full_text': 'f',
        'url': 'url', 'from_date': '2025-07-01', 'to_date': '2025-07-10',
        'image': 'image', 'event_id': 'EVENT_333', 'price': '300₽', 'price_int': 400, 'category': 'Леукция', 'address': 'address',
        'ticket_url': 'ticket_url', 'source': 'Other'

    }
    expected_event = Event(**mock_event_data)

    monkeypatch.setattr(crud_module.Event, 'from_database', lambda data: expected_event)

    # Act: Call the function
    result = crud_module.get_ready_to_post_events()

    # Assert: Check if the result is as expected
    assert len(result) == 1
    assert result[0].title == 'Test Event'
    assert result[0].status == 'ReadyToPost'


# --- route_events_to_api ---------------------------------------------------

MSK = timezone(timedelta(hours=3))


def _e2p(idx, *, status='ReadyToPost', is_ready=None, score=50,
         main_category_id=1, days_ahead=2):
    """Минимальный билдер Events2Posts для тестов route_events_to_api."""
    base = datetime.now(MSK) + timedelta(days=days_ahead)
    return Events2Posts(
        title=f'evt-{idx}',
        event_id=f'EVT-{idx}',
        status=status,
        is_ready=is_ready,
        score=score,
        main_category_id=main_category_id,
        from_date=base,
        to_date=base + timedelta(hours=2),
        source='test',
        url='', post='', full_text='', ticket_url='',
    )


def _seed_channel_queue(db, n: int, days_ahead: int = 3):
    """Готовая к каналу очередь (ReadyToPost & is_ready=True) — для прохождения safety floor."""
    for i in range(n):
        db.add(_e2p(f'queue-{i}', is_ready=True, score=80, days_ahead=days_ahead))
    db.commit()


def test_route_events_to_api_respects_safety_floor(db_session_fixture):
    db = db_session_fixture
    # Очередь короче min_channel_queue=5
    _seed_channel_queue(db, n=3)
    # И есть событие, которое по критериям могло бы уйти
    db.add(_e2p('candidate', score=10))
    db.commit()

    routed = crud_module.route_events_to_api(min_channel_queue=5)
    assert routed == []
    # Кандидат остался в ReadyToPost
    cand = db.query(Events2Posts).filter_by(event_id='EVT-candidate').one()
    assert cand.status == 'ReadyToPost'


def test_route_events_to_api_selects_by_each_criterion(db_session_fixture):
    db = db_session_fixture
    _seed_channel_queue(db, n=20)
    # 1) hard_min_score
    db.add(_e2p('trash', score=20, main_category_id=1, days_ahead=3))
    # 2) low score + low_category
    db.add(_e2p('low-cat', score=50, main_category_id=14, days_ahead=3))
    # 3) far date + слабый score
    db.add(_e2p('far-weak', score=70, main_category_id=1, days_ahead=30))
    # Контрольные — не должны уходить
    db.add(_e2p('keep-high', score=80, main_category_id=1, days_ahead=3))
    db.add(_e2p('keep-low-but-good-cat', score=50, main_category_id=1, days_ahead=3))
    db.add(_e2p('far-strong', score=90, main_category_id=1, days_ahead=30))
    db.add(_e2p('far-unscored', score=None, main_category_id=1, days_ahead=30))
    db.commit()

    routed_ids = crud_module.route_events_to_api(
        min_score=55, hard_min_score=35, low_category_ids=[2, 14],
        far_days=21, far_min_score=75, min_channel_queue=5,
    )

    def status_of(eid):
        return db.query(Events2Posts).filter_by(event_id=eid).one().status

    assert status_of('EVT-trash') == 'OnlyApi'
    assert status_of('EVT-low-cat') == 'OnlyApi'
    assert status_of('EVT-far-weak') == 'OnlyApi'
    assert status_of('EVT-keep-high') == 'ReadyToPost'
    assert status_of('EVT-keep-low-but-good-cat') == 'ReadyToPost'
    assert status_of('EVT-far-strong') == 'ReadyToPost'
    assert status_of('EVT-far-unscored') == 'ReadyToPost'
    assert len(routed_ids) == 3


def test_route_events_to_api_skips_is_ready_and_past(db_session_fixture):
    db = db_session_fixture
    _seed_channel_queue(db, n=20)
    # is_ready=True — AI уже вложился, не выкидываем
    db.add(_e2p('ai-prepped', is_ready=True, score=10, days_ahead=3))
    # from_date в прошлом — `update_expired_events` сам разрулит
    db.add(_e2p('past', is_ready=None, score=10, days_ahead=-1))
    db.commit()

    crud_module.route_events_to_api(min_channel_queue=5)

    assert db.query(Events2Posts).filter_by(event_id='EVT-ai-prepped').one().status == 'ReadyToPost'
    assert db.query(Events2Posts).filter_by(event_id='EVT-past').one().status == 'ReadyToPost'


def test_get_events_by_date_and_category_includes_only_api(db_session_fixture):
    db = db_session_fixture
    now = datetime.now(MSK)
    db.add(Events2Posts(
        title='only-api-evt', event_id='OA-1', status='OnlyApi', is_ready=None,
        from_date=now + timedelta(days=2), to_date=now + timedelta(days=2, hours=2),
        source='test', url='', post='', full_text='', ticket_url='',
    ))
    db.commit()

    params = EventRequestParameters(
        date_from=now - timedelta(days=1),
        date_to=now + timedelta(days=10),
        status='public',  # всё, кроме 'all', включает publicly-valid предикат
        limit=50,
    )
    result = crud_module.get_events_by_date_and_category(params)
    titles = [e['title'] for e in result['events']]
    assert 'only-api-evt' in titles


def test_valid_events_overnight_party_only_on_start_day(db_session_fixture):
    db = db_session_fixture
    base = (datetime.now(MSK) + timedelta(days=5)).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )

    def add(event_id, start, end):
        db.add(Events2Posts(
            title=event_id, event_id=event_id, status='OnlyApi', is_ready=None,
            from_date=start, to_date=end,
            source='test', url='', post='', full_text='', ticket_url='',
        ))

    add('party', base + timedelta(hours=23), base + timedelta(days=1, hours=6))
    add('two-day', base + timedelta(hours=12), base + timedelta(days=1, hours=20))
    add('long', base - timedelta(days=3), base + timedelta(days=1, hours=3))
    db.commit()

    next_day = base + timedelta(days=1)
    params = EventRequestParameters(
        date_from=next_day, date_to=next_day, status='public', limit=50,
    )
    titles = {e['title'] for e in crud_module.get_events_by_date_and_category(params)['events']}
    assert titles == {'two-day', 'long'}

    params = EventRequestParameters(date_from=base, date_to=base, status='public', limit=50)
    titles = {e['title'] for e in crud_module.get_events_by_date_and_category(params)['events']}
    assert titles == {'party', 'two-day', 'long'}


# --- find_exhibition_duplicate --------------------------------------------


def _exhibition(idx, *, title, place_id, status='Posted', main_category_id=11,
                explored_days_ago=10):
    explored = datetime.now(timezone.utc) - timedelta(days=explored_days_ago)
    base = datetime.now(MSK) + timedelta(days=5)
    return Events2Posts(
        title=title,
        event_id=f'EX-{idx}',
        status=status,
        main_category_id=main_category_id,
        place_id=place_id,
        from_date=base,
        to_date=base + timedelta(hours=2),
        explored_date=explored,
        source='timepad',
        url='', post='', full_text='', ticket_url='',
    )


def test_find_exhibition_duplicate_detects_same_place_similar_title(db_session_fixture):
    db = db_session_fixture
    # Realistic Timepad re-issue: identical title at the same place, different from_date.
    db.add(_exhibition(1, title='Выставка Кустодиева в Михайловском саду', place_id=42))
    db.commit()

    dup = crud_module.find_exhibition_duplicate(
        title='Выставка Кустодиева в Михайловском саду',
        place_id=42, main_category_id=11,
    )
    assert dup != 0


def test_find_exhibition_duplicate_ignores_different_place(db_session_fixture):
    db = db_session_fixture
    db.add(_exhibition(1, title='Выставка Кустодиева в Михайловском саду', place_id=42))
    db.commit()

    dup = crud_module.find_exhibition_duplicate(
        title='Выставка Кустодиева в Михайловском саду',
        place_id=99, main_category_id=11,
    )
    assert dup == 0


def test_find_exhibition_duplicate_ignores_non_exhibitions(db_session_fixture):
    db = db_session_fixture
    db.add(_exhibition(1, title='Концерт группы X', place_id=42, main_category_id=1))
    db.commit()

    # Even with category-id mismatch in fixture, the helper short-circuits on caller's id.
    dup = crud_module.find_exhibition_duplicate(
        title='Концерт группы X', place_id=42, main_category_id=1,
    )
    assert dup == 0


def test_find_exhibition_duplicate_respects_lookup_window(db_session_fixture):
    db = db_session_fixture
    db.add(_exhibition(1, title='Old Show', place_id=42, explored_days_ago=400))
    db.commit()

    dup = crud_module.find_exhibition_duplicate(
        title='Old Show', place_id=42, main_category_id=11, lookup_days=180,
    )
    assert dup == 0


def test_find_exhibition_duplicate_ignores_rejected_status(db_session_fixture):
    db = db_session_fixture
    db.add(_exhibition(1, title='Rejected Show', place_id=42, status='Rejected'))
    db.add(_exhibition(2, title='Expired Show', place_id=42, status='Expired'))
    db.commit()

    assert crud_module.find_exhibition_duplicate(
        title='Rejected Show', place_id=42, main_category_id=11,
    ) == 0
    assert crud_module.find_exhibition_duplicate(
        title='Expired Show', place_id=42, main_category_id=11,
    ) == 0


def test_find_exhibition_duplicate_sees_through_emoji_and_boilerplate(db_session_fixture):
    """The stored title carries an AI-added emoji, the incoming one — Timepad's
    "Входной билет на ..." wrapper. Both must still match the same core."""
    db = db_session_fixture
    db.add(_exhibition(1, title='💭 Выставка «Так не бывает»', place_id=42))
    db.commit()

    dup = crud_module.find_exhibition_duplicate(
        title='Входной билет на выставку «Так не бывает»',
        place_id=42, main_category_id=11,
    )
    assert dup != 0


# --- embedding dedup helpers ----------------------------------------------


def test_dates_overlap():
    d = lambda day: datetime(2026, 7, day)
    # Intersecting ranges
    assert crud_module._dates_overlap(d(1), d(10), d(5), d(15)) is True
    # Touching boundaries count as overlap
    assert crud_module._dates_overlap(d(1), d(5), d(5), d(9)) is True
    # Disjoint ranges
    assert crud_module._dates_overlap(d(1), d(4), d(5), d(9)) is False
    # Missing to_date falls back to from_date
    assert crud_module._dates_overlap(d(3), None, d(1), d(5)) is True
    assert crud_module._dates_overlap(d(7), None, d(1), d(5)) is False
    # Missing from_date → no overlap claim
    assert crud_module._dates_overlap(None, None, d(1), d(5)) is False


def test_enrich_event_from_duplicate_fills_only_empty_fields(db_session_fixture):
    db = db_session_fixture
    survivor = _exhibition(1, title='Выставка Тело', place_id=42)
    survivor.image = ''
    survivor.price = '500₽'  # already set — must not be overwritten
    db.add(survivor)
    db.commit()

    updated = crud_module._enrich_event_from_duplicate(
        db,
        survivor.id,
        {'image': 'https://img.example/1.jpg', 'price': '300₽', 'ticket_url': 'https://t.example'},
    )

    assert 'image' in updated and 'ticket_url' in updated
    assert 'price' not in updated
    assert survivor.image == 'https://img.example/1.jpg'
    assert survivor.price == '500₽'


# --- Place category override --------------------------------------------------

def _place(db, place_id, *, name='Standup Club', category=None):
    db.add(Place(
        id=place_id, place_name=name, place_address='addr', place_url='url',
        place_metro='metro', place_image='img', category=category,
    ))


def test_load_place_category_overrides_resolves_id_and_skips_empty(db_session_fixture):
    db = db_session_fixture
    db.add(Category(id=10, name='Стэндап'))
    _place(db, 1, category='Стэндап')        # resolvable to id 10
    _place(db, 2, category='  ')             # whitespace only -> skipped
    _place(db, 3, category=None)             # null -> skipped
    _place(db, 4, category='Несуществующая')  # no Category row -> id None
    db.commit()

    overrides = crud_module._load_place_category_overrides(db)

    assert overrides == {
        1: ('Стэндап', 10),
        4: ('Несуществующая', None),
    }


def test_apply_place_category_override_sets_category_and_main_id():
    event_dict = {'place_id': 1, 'category': 'Концерты'}
    crud_module._apply_place_category_override(event_dict, {1: ('Стэндап', 10)})
    assert event_dict['category'] == 'Стэндап'
    assert event_dict['main_category_id'] == 10


def test_apply_place_category_override_without_known_id_keeps_main_id_unset():
    event_dict = {'place_id': 4, 'category': 'Концерты'}
    crud_module._apply_place_category_override(event_dict, {4: ('Несуществующая', None)})
    assert event_dict['category'] == 'Несуществующая'
    assert 'main_category_id' not in event_dict


def test_apply_place_category_override_noop_without_match():
    no_place = {'category': 'Концерты'}
    crud_module._apply_place_category_override(no_place, {1: ('Стэндап', 10)})
    assert no_place == {'category': 'Концерты'}

    unlisted = {'place_id': 99, 'category': 'Концерты'}
    crud_module._apply_place_category_override(unlisted, {1: ('Стэндап', 10)})
    assert unlisted == {'place_id': 99, 'category': 'Концерты'}


def test_create_event_drops_main_category_id_for_not_approved(db_session_fixture):
    db = db_session_fixture
    # main_category_id has no column on EventsNotApproved — must be dropped, not crash.
    result = crud_module.create_event(
        db,
        {
            'event_id': 'e1', 'title': 'Стендап вечер', 'url': 'u', 'ticket_url': 't',
            'source': 'timepad', 'category': 'Стэндап', 'main_category_id': 10,
        },
        EventsNotApproved,
    )
    row = db.query(EventsNotApproved).get(result['id'])
    assert row.category == 'Стэндап'
    assert not hasattr(EventsNotApproved, 'main_category_id')


def test_telegram_collection_saves_and_processes_each_post_once(db_session_fixture, monkeypatch):
    from types import SimpleNamespace

    from davai_s_nami_bot import celery_tasks, city_context

    db = db_session_fixture
    now = datetime.now(timezone.utc)
    first_start = (now + timedelta(days=7)).replace(tzinfo=None).isoformat()
    second_start = (now + timedelta(days=8)).replace(tzinfo=None).isoformat()
    post = SimpleNamespace(
        event_id='TG-channel-123', title='Праздничный концерт',
        full_text='Концерт 12 декабря', url='https://t.me/channel/123',
        from_date=now, image=None,
    )
    item = SimpleNamespace(
        title=post.title, from_date=first_start, to_date=None,
        ticket_url='', price_int=1000, price='1000 ₽', prepared_text='',
        address='', category='Концерты',
    )
    second_item = SimpleNamespace(
        **{**vars(item), 'title': 'Лекция о театре', 'from_date': second_start,
           'category': 'Лекции'},
    )
    extractor = MagicMock()
    extractor._parse_datetime.side_effect = lambda value: datetime.fromisoformat(value) if value else None
    extractor.analyze_text.return_value = SimpleNamespace(
        error=None, tokens=None, is_event=True, events=[item, second_item],
    )
    lock = MagicMock()
    lock.acquire.return_value = True
    monkeypatch.setattr(celery_tasks, 'redis_client', MagicMock(lock=MagicMock(return_value=lock)))
    monkeypatch.setattr(celery_tasks, 'settings', SimpleNamespace(
        escraper_parameters={'tg': {'channels': ['channel']}},
        timezone='Europe/Moscow', city_name='Казань',
    ))
    monkeypatch.setattr(celery_tasks, 'get_msk_today', lambda: now)
    monkeypatch.setattr(celery_tasks.events, 'run_scraper', lambda *args: [post])
    monkeypatch.setattr(celery_tasks, 'RawTextEventExtractor', lambda: extractor)
    # Production get_db_session commits this operation before promotion selects
    # candidates, while the nested SQLite test fixture deliberately doesn't.
    complete = crud_module.complete_telegram_post

    def complete_with_flush(post_id, candidates):
        count = complete(db, post_id, candidates)
        db.flush()
        return count

    monkeypatch.setattr(crud_module, "complete_telegram_post", complete_with_flush)
    model_label = "test:embedding"
    embed = MagicMock(return_value=[[1.0, 0.0] for _ in range(2)])
    monkeypatch.setattr(celery_tasks, "EmbeddingClient", lambda **_: SimpleNamespace(
        model_label=model_label, embed_batch=embed,
    ))
    monkeypatch.setattr(celery_tasks, "current_embedding_model_label", lambda: model_label)
    # The repo's SQLite fixture doesn't support pgvector's cosine operator.
    monkeypatch.setattr(crud_module, "find_embedding_duplicate", lambda **_: None)
    upload = MagicMock()
    monkeypatch.setattr(celery_tasks.upload_event_images_to_s3, "apply_async", upload)

    with city_context.use_city('kzn'):
        first = celery_tasks.collect_telegram_candidates.run()
        assert (first['added'], first['promoted']) == (2, 2)
        db.flush()
        second = celery_tasks.collect_telegram_candidates.run()
        assert (second['added'], second['promoted']) == (0, 0)
        rows = db.query(EventsNotApproved).order_by(EventsNotApproved.id).all()
        events = db.query(Events2Posts).all()
        assert crud_module.get_not_approved_events_for_processing(db) == []

    original, = rows
    assert (original.source, original.status, original.approved, original.city_id) == (
        'TG', 'extracted', False, 'kzn',
    )
    assert {row.title for row in events} == {item.title, second_item.title}
    assert all((row.source, row.status, row.city_id) == ("telegram", "OnlyApi", "kzn")
               and row.score is not None and row.embedding_model == model_label
               and row.score_breakdown["routing"]["reason"] == "telegram_digest"
               for row in events)
    assert len({row.event_id for row in [original, *events]}) == 3
    embed.assert_called_once()
    upload.assert_called_once_with(args=[[row.id for row in events]])
    assert original.from_date is None
    assert original.to_date == original.explored_date + timedelta(days=3)
    assert (original.post, original.price, original.address) == ('', '', '')
    extractor.analyze_text.assert_called_once()


def test_telegram_auto_promotion_skips_source_messages_and_respects_score(db_session_fixture):
    from davai_s_nami_bot.city_context import use_city

    db = db_session_fixture
    future = datetime.now(timezone.utc) + timedelta(days=2)
    fields = dict(from_date=future, to_date=future, category='Концерты',
                  url='https://t.me/channel/123', ticket_url='', city_id='kzn')
    with use_city('kzn'):
        db.add_all([
            EventsNotApproved(**fields, event_id='TG-channel-123', title='Исходный пост',
                              source='TG', status='extracted', score=95),
            EventsNotApproved(**fields, event_id='TG-event-first', title='Первый концерт',
                              source='telegram', status='new', score=80),
            EventsNotApproved(**fields, event_id='TG-event-second', title='Второй концерт',
                              source='telegram', status='new', score=79),
        ])
        db.commit()

        promoted, = crud_module.auto_promote_high_score_events(db, min_score=55)
        assert db.query(Events2Posts).filter_by(id=promoted).one().event_id == 'TG-event-first'
        assert {row.event_id for row in db.query(EventsNotApproved).all()} == {
            'TG-channel-123', 'TG-event-second',
        }


def test_telegram_promotion_dedup_preserves_reruns_and_city(db_session_fixture, monkeypatch):
    from davai_s_nami_bot.city_context import use_city
    from davai_s_nami_bot.scoring import can_return_to_channel

    db = db_session_fixture
    start = datetime.now(timezone.utc) + timedelta(days=7)
    model = "test:embedding"
    semantic = MagicMock(return_value=None)
    monkeypatch.setattr(crud_module, "find_embedding_duplicate", semantic)

    def candidate(number, title="Концерт «Новая музыка»", **overrides):
        fields = {
            "event_id": "TG-" + f"{number:024x}", "title": title, "source": "telegram",
            "from_date": start, "to_date": start, "status": "new", "score": 35,
            "url": "https://t.me/channel/1", "ticket_url": "", "embedding": [1.0, 0.0],
            "embedding_model": model, "category": "Концерты",
        }
        return EventsNotApproved(**(fields | overrides))

    with use_city("spb"):
        other_city = candidate(11)
        db.add(other_city)
        db.flush()
        other_city_id = other_city.id
    with use_city("kzn"):
        base, repost, rerun, other, no_vector, stale, rejected, past, raw = [
            candidate(1),
            candidate(2, "🎵 Концерт «Новая музыка»", url="https://t.me/channel/2", score=34),
            candidate(3, from_date=start + timedelta(days=1), to_date=start + timedelta(days=1)),
            candidate(4, "Выступление «Другая музыка»"),
            candidate(5, embedding=None, embedding_model=None, score=90),
            candidate(6, embedding_model="previous"),
            candidate(7, status="rejected"),
            candidate(8, from_date=start - timedelta(days=8)),
            candidate(9, source="TG"),
        ]
        db.add_all([base, repost, rerun, other, no_vector, stale, rejected, past, raw])
        db.flush()
        batch = crud_module.get_telegram_promotion_ids(db)
        assert set(batch) == {e.id for e in [base, repost, rerun, other, no_vector, stale]}
        assert not crud_module.auto_promote_high_score_events(db, min_score=55)
        assert not crud_module.auto_reject_low_score_events(db, max_score=39)
        result = crud_module.promote_telegram_candidates(db, batch + [other_city_id], model)
        db.flush()
        events = db.query(Events2Posts).all()
        assert set(result) == {e.id for e in events}
        assert {e.event_id for e in events} == {base.event_id, rerun.event_id, other.event_id}
        assert all(e.status == "OnlyApi" and e.city_id == "kzn" for e in events)
        assert all(not can_return_to_channel("OnlyApi", 99, {
            **e.score_breakdown, "editorial": {"score": 99}, "publications": [{"kind": "digest"}],
        }) for e in events)
        assert repost.status == "duplicate"
        assert no_vector.status == stale.status == "new"
        assert semantic.call_count == 3


def test_telegram_collection_retries_backlog_without_new_posts(monkeypatch):
    from types import SimpleNamespace
    from davai_s_nami_bot import celery_tasks

    lock = MagicMock()
    lock.acquire.return_value = True
    monkeypatch.setattr(celery_tasks, "redis_client", MagicMock(lock=MagicMock(return_value=lock)))
    monkeypatch.setattr(celery_tasks, "settings", SimpleNamespace(
        escraper_parameters={"tg": {"channels": ["channel"]}},
        timezone="Europe/Moscow", city_name="Казань",
    ))
    monkeypatch.setattr(celery_tasks.events, "run_scraper", lambda *args: [])
    monkeypatch.setattr(celery_tasks.crud, "find_events_by_event_ids", lambda ids: [])
    monkeypatch.setattr(celery_tasks.crud, "get_new_telegram_posts", lambda *args: [])
    monkeypatch.setattr(celery_tasks.crud, "get_telegram_promotion_ids", lambda: [7])
    monkeypatch.setattr(celery_tasks, "current_embedding_model_label", lambda: "test:current")
    embedding = MagicMock(side_effect=[RuntimeError("temporary outage"), {"embedded": 1}])
    write = MagicMock(return_value=[8])
    upload = MagicMock()
    monkeypatch.setattr(celery_tasks, "embed_unembedded_events", embedding)
    monkeypatch.setattr(celery_tasks.crud, "promote_telegram_candidates", write)
    monkeypatch.setattr(celery_tasks.upload_event_images_to_s3, "apply_async", upload)
    monkeypatch.setattr(celery_tasks, "RawTextEventExtractor", MagicMock(
        side_effect=AssertionError("no raw posts should mean no extraction call"),
    ))

    assert celery_tasks.collect_telegram_candidates.run()["promoted"] == 0
    write.assert_not_called()
    upload.assert_not_called()
    assert celery_tasks.collect_telegram_candidates.run()["promoted"] == 1
    write.assert_called_once_with([7], "test:current")
    upload.assert_called_once_with(args=[[8]])
    assert embedding.call_count == 2


# --- get_place_reputation -----------------------------------------------------

def _rep_e2p(idx, *, place_id, status):
    base = datetime.now(MSK) + timedelta(days=3)
    return Events2Posts(
        title=f'r-{idx}', event_id=f'R-{idx}', status=status, place_id=place_id,
        from_date=base, to_date=base + timedelta(hours=2), source='timepad',
        url='', post='', full_text='', ticket_url='',
    )


def _rep_na(idx, *, place_id, status, score):
    base = datetime.now(MSK) + timedelta(days=3)
    return EventsNotApproved(
        title=f'n-{idx}', event_id=f'N-{idx}', status=status, place_id=place_id,
        score=score, from_date=base, to_date=base + timedelta(hours=2),
        source='timepad', url='', full_text='', ticket_url='',
    )


def test_get_place_reputation_aggregates_statuses(db_session_fixture):
    db = db_session_fixture
    db.add_all([
        _rep_e2p(1, place_id=7, status='Posted'),
        _rep_e2p(2, place_id=7, status='Posted'),
        _rep_e2p(3, place_id=7, status='ReadyToPost'),
        _rep_e2p(4, place_id=7, status='OnlyApi'),
        _rep_e2p(5, place_id=7, status='Rejected'),
        _rep_e2p(6, place_id=7, status='Expired'),  # neutral, ignored
    ])
    db.commit()

    rep = crud_module.get_place_reputation()
    assert rep[7] == {"posted": 2, "ready": 1, "onlyapi": 1, "rejected": 1, "spam": 0}


def test_get_place_reputation_excludes_auto_rejected(db_session_fixture):
    db = db_session_fixture
    db.add_all([
        # auto-rejected (low score) — must NOT count
        _rep_na(1, place_id=9, status='rejected', score=20),
        # informed rejection (high score) — counts
        _rep_na(2, place_id=9, status='rejected', score=60),
        # spam counts regardless of score
        _rep_na(3, place_id=9, status='spam', score=10),
        # duplicate never counts
        _rep_na(4, place_id=9, status='duplicate', score=90),
    ])
    db.commit()

    rep = crud_module.get_place_reputation(auto_reject_threshold=39)
    assert rep[9]["rejected"] == 1
    assert rep[9]["spam"] == 1

_REP_CONFIG = {"enabled": True, "repetition_penalty": -20, "repetition_window_days": 14}


def _rep_row(title):
    now = datetime.now(timezone.utc)
    return EventsNotApproved(
        title=title, event_id=f'R-{title}-{now.timestamp()}', status='new',
        explored_date=now, from_date=now + timedelta(days=3), source='timepad',
        url='', full_text='', ticket_url='',
    )


def _rescored_penalty(db, row):
    db.refresh(row)
    return row.score_breakdown["repetition_penalty"]


def test_recalculate_event_score_ignores_own_title(db_session_fixture, monkeypatch):
    db = db_session_fixture
    monkeypatch.setattr(crud_module, '_get_scoring_config', lambda: _REP_CONFIG)
    row = _rep_row('Концерт группы Кино в клубе')
    db.add(row)
    db.flush()

    crud_module.recalculate_event_score(row.id, table='events_eventsnotapprovednew')
    assert _rescored_penalty(db, row) == 0

    db.add(_rep_row('Концерт группы Кино в клубе'))
    db.flush()
    crud_module.recalculate_event_score(row.id, table='events_eventsnotapprovednew')
    assert _rescored_penalty(db, row) == -20


def test_recalculate_scores_bulk_ignores_own_title(db_session_fixture, monkeypatch):
    db = db_session_fixture
    monkeypatch.setattr(crud_module, '_get_scoring_config', lambda: _REP_CONFIG)
    alone = _rep_row('Лекция о советском модернизме')
    other = _rep_row('Концерт группы Кино в клубе')
    db.add_all([alone, other])
    db.flush()

    crud_module.recalculate_scores_bulk(
        table='events_eventsnotapprovednew', ids=[alone.id, other.id], only_null=False
    )
    assert _rescored_penalty(db, alone) == 0
    assert _rescored_penalty(db, other) == 0


_RUN_START = datetime(2030, 6, 1, 10, 0)


def _run_e2p(title, *, org='myth-gallery', days=20, offset=0, status='Posted', place_id=None):
    start = _RUN_START + timedelta(days=offset)
    return Events2Posts(
        title=title, event_id=f'RUN-{title}-{offset}-{days}', status=status,
        place_id=place_id, from_date=start, to_date=start + timedelta(days=days),
        explored_date=datetime.now(timezone.utc), source='timepad',
        url=f'https://{org}.timepad.ru/event/{offset}{days}/', post='', full_text='',
        ticket_url='',
    )


def _day_ticket(title, *, org='myth-gallery', offset=5, place_id=None):
    start = _RUN_START + timedelta(days=offset)
    return {
        'title': title, 'url': f'https://{org}.timepad.ru/event/9{offset}/',
        'ticket_url': '', 'place_id': place_id,
        'from_date': start, 'to_date': start + timedelta(hours=8),
    }


@pytest.mark.parametrize(
    'event_from, event_to, expected',
    [
        (_RUN_START + timedelta(days=5), _RUN_START + timedelta(days=5, hours=8), True),
        (_RUN_START - timedelta(hours=12), None, True),
        (_RUN_START + timedelta(days=25), None, False),
        (_RUN_START, _RUN_START + timedelta(days=20), False),
    ],
)
def test_is_inside_run(event_from, event_to, expected):
    run_to = _RUN_START + timedelta(days=20)
    assert crud_module.is_inside_run(event_from, event_to, _RUN_START, run_to) is expected


def test_is_inside_run_ignores_short_parents():
    assert not crud_module.is_inside_run(
        _RUN_START, None, _RUN_START, _RUN_START + timedelta(days=1)
    )


def test_find_run_parent_matches_day_ticket_of_same_organizer(db_session_fixture):
    db = db_session_fixture
    run = _run_e2p('🐢 Выставка «Ритмы внутреннего моря»')
    db.add(run)
    db.flush()

    assert crud_module.find_run_parent(event=_day_ticket('🌺 Ритмы внутреннего моря')) == run.id
    assert crud_module.find_run_parent(
        event=_day_ticket('Ритмы внутреннего моря', org='other-gallery')
    ) == 0
    assert crud_module.find_run_parent(event=_day_ticket('Artist-talk «Если нашёл перо»')) == 0
    assert crud_module.find_run_parent(
        event=_day_ticket('Ритмы внутреннего моря', offset=30)
    ) == 0


def test_find_run_parent_by_place_without_organizer_host(db_session_fixture):
    db = db_session_fixture
    run = _run_e2p('Выставка «Тело»', place_id=901)
    run.url = 'https://example.com/telo'
    db.add(run)
    db.flush()

    ticket = _day_ticket('Входной билет на выставку «Тело»', place_id=901)
    ticket['url'] = 'https://qtickets.ru/event/1'
    assert crud_module.find_run_parent(event=ticket) == run.id


def test_dedupe_ready_queue_demotes_day_tickets_inside_run(db_session_fixture):
    db = db_session_fixture
    run = _run_e2p('Выставка «Фокус: Перформанс»', status='ReadyToPost')
    ticket = _run_e2p('Фокус: Перформанс', days=0, offset=3, status='ReadyToPost')
    ticket.to_date = ticket.from_date + timedelta(hours=8)
    other = _run_e2p('Artist-talk «Если нашёл перо»', days=0, offset=4, status='ReadyToPost')
    other.to_date = other.from_date + timedelta(hours=2)
    db.add_all([run, ticket, other])
    db.flush()

    result = crud_module.dedupe_ready_queue()

    assert result['decisions'] == [
        {'id': ticket.id, 'new_status': 'Duplicate', 'duplicate_of': run.id, 'distance': None}
    ]
    assert (run.status, ticket.status, other.status) == ('ReadyToPost', 'Duplicate', 'ReadyToPost')
