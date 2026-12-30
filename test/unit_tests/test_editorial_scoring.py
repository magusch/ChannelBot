import json
import logging
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone, time

import pytest
from davai_s_nami_bot.scoring import (
    calculate_score, apply_taste_to_breakdown, parse_breakdown,
    merge_editorial_result, routing_locked, can_return_to_channel, editorial_adjustment,
    has_source_conflict, is_cover_concert, publication_priority,
)
from davai_s_nami_bot import crud
from davai_s_nami_bot.content_generator import services
from davai_s_nami_bot.database.models import Events2Posts, PostingTime


def test_full_recalculation_preserves_metadata_without_accumulating():
    event = {'title': 'Лекция', 'price_int': 0, 'score_breakdown': json.dumps(json.dumps({
        'editorial': {'score': 90}, 'manual': {'score': 100},
        'manual_transfer': {'target': 'ReadyToPost'}, 'publications': [{'kind': 'digest'}],
    }))}
    first = calculate_score(event, [], None, {"enabled": True})
    event['score_breakdown'] = first.to_json()
    second = calculate_score(event, [], None, {"enabled": True})
    assert first.total == second.total
    bd = parse_breakdown(second.to_json())
    assert bd['rating_adjustment'] == 10
    assert bd['publications'] == [{'kind': 'digest'}]
    assert routing_locked(bd)
    third = apply_taste_to_breakdown(bd, 80, {})
    assert apply_taste_to_breakdown(third, 80, {}) == third


def test_model_cannot_overwrite_manual_metadata_or_total():
    event = {'score_breakdown': {'total': 70, 'manual_transfer': None, 'manual': {'score': 100}, 'rating_adjustment': 5}}
    result = merge_editorial_result(event, {'prepared_text': 'Text', 'score': 100,
        'score_breakdown': {'manual': {}}, 'editorial': {'score': 90, 'reason': 'Facts'}})
    assert result['score'] == 75
    assert result['score_breakdown']['manual']['score'] == 100
    assert routing_locked(result['score_breakdown'])
    assert event['score_breakdown']['total'] == 70


@pytest.mark.parametrize('rating', [True, -1, 101, '100', float('nan'), None])
def test_invalid_ai_rating_has_no_effect(rating):
    result = merge_editorial_result({}, {'editorial': {'score': rating}})
    assert 'score_breakdown' not in result


def test_zero_is_a_valid_rating():
    result = merge_editorial_result({}, {'editorial': {'score': 0}})
    assert editorial_adjustment(result['score_breakdown']) == -5


def test_fact_review_requires_source_and_keeps_prior_conflict_without_new_evidence():
    answer = {'prepared_text': 'Текст', 'fact_check': {'status': 'conflict', 'reason': 'Другая площадка'}}
    assert not has_source_conflict(merge_editorial_result(
        {'source_page_excerpt': ''}, answer,
    )['score_breakdown'])
    checked = merge_editorial_result({'source_page_excerpt': 'Место: Ленинское'}, answer)
    assert has_source_conflict(checked['score_breakdown'])
    retry = merge_editorial_result({**checked, 'source_page_excerpt': ''}, answer)
    assert has_source_conflict(retry['score_breakdown'])


def test_return_requires_provenance_and_respects_manual_transfer():
    bd = {'editorial': {'score': 100}}
    assert not can_return_to_channel('Posted', 90, bd)
    assert not can_return_to_channel('OnlyApi', 90, bd)
    bd['routing'] = {'reason': 'capacity'}
    assert can_return_to_channel('OnlyApi', 90, bd)
    bd['manual_transfer'] = False
    assert not can_return_to_channel('OnlyApi', 90, bd)
    bd.pop('manual_transfer')
    bd['publications'] = [{'kind': 'digest'}]
    assert can_return_to_channel('Posted', 90, bd)
    bd['publications'].append({'kind': 'individual'})
    assert not can_return_to_channel('Posted', 90, bd)


def event_row(idx, **overrides):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fields = dict(id=idx, event_id=f'E{idx}', title='Concert', status='ReadyToPost',
                  city_id='spb', url='https://example.com', ticket_url='', source='TC',
                  queue=idx*2, score=80, from_date=now+timedelta(days=5),
                  to_date=now+timedelta(days=5, hours=2), score_breakdown={})
    fields.update(overrides)
    return Events2Posts(**fields)



@pytest.mark.parametrize('title,category,category_id,expected', [
    ('Кавер-концерт: песни Кино', 'Концерты', 1, True),
    ('Трибьют Кино', 'Концерты', 1, True),
    ('Кавер-концерт: песни Кино', None, None, True),
    ('A Night with a Cover Band', None, None, True),
    ('Трибьют Тарковскому', 'Кино', 3, False),
    ('Лекция о каверах', 'Лекции', 4, False),
    ('Концерт группы «Каверна»', 'Концерты', 1, False),
    ('Авторский концерт', 'Концерты', 1, False),
])
def test_cover_demotion_needs_title_and_music_context(title, category, category_id, expected):
    assert is_cover_concert(title, category, category_id) is expected


def test_publication_priority_upgrades_existing_bonus_once_and_keeps_eligibility():
    good = {'total': 76, 'rating_adjustment': 5, 'editorial': {'score': 96},
            'routing': {'reason': 'capacity'}}
    plain = {'total': 85, 'rating_adjustment': -2, 'editorial': {'score': 55}}
    assert publication_priority(76, good, 'Авторский концерт', main_category_id=1) == 86
    assert publication_priority(85, plain, 'Лекция', main_category_id=4) == 81
    assert publication_priority(76, good, 'Трибьют Pink Floyd', main_category_id=1) == 76
    assert publication_priority(76, {}, 'Трибьют Pink Floyd', main_category_id=1) == 56
    assert can_return_to_channel('OnlyApi', 76, good)
    assert good['total'] == 76


def test_prepare_prefers_high_priority_without_missing_deadline_or_starving_oldest(db_session_fixture):
    now = datetime.now(timezone.utc)
    db = db_session_fixture
    db.add_all([
        event_row(8010, score=40, post_date=now + timedelta(hours=1)),  # public slot is imminent
        event_row(8011, score=85, title='Авторский концерт', main_category_id=1),
        event_row(8012, score=80, title='Перформанс', main_category_id=9),
        event_row(8013, score=92, title='Трибьют Queen', main_category_id=1),
        event_row(8014, score=59, explored_date=now - timedelta(days=20)),
        event_row(8015, score=83, title='Музыкальный фестиваль', main_category_id=6),
        event_row(8016, score=100, score_breakdown={'fact_check': {'status': 'conflict'}}),
        event_row(8017, score=100, status='OnlyApi'),
    ])
    # Rows with no recorded arrival date would otherwise use the legacy ID fallback.
    for row in db.new:
        if not row.explored_date:
            row.explored_date = now - timedelta(days=1)
    db.commit()

    assert [e['id'] for e in crud.get_unprepared_events(db=db, limit=5)] == [8010, 8011, 8015, 8012, 8014]
    assert [e['id'] for e in crud.get_unprepared_events(db=db, limit=1, statuses=('OnlyApi',), queue_head=0)] == [8017]
    assert db.get(Events2Posts, 8013).status == 'ReadyToPost'


def test_channel_schedule_uses_editorial_priority_without_revoking_api_access():
    now = datetime(2027, 1, 2, 6, tzinfo=timezone.utc)
    start = now + timedelta(days=1, hours=6)
    rows = [
        event_row(8051, score=85, is_ready=True, from_date=start, to_date=start+timedelta(hours=2),
                  title='Лекция', main_category_id=4,
                  score_breakdown={'total': 85, 'rating_adjustment': -2, 'editorial': {'score': 55}}),
        event_row(8052, score=76, is_ready=True, from_date=start, to_date=start+timedelta(hours=2),
                  title='Авторский концерт', main_category_id=1,
                  score_breakdown={'total': 76, 'rating_adjustment': 5, 'editorial': {'score': 96}}),
        event_row(8053, score=96, is_ready=True, from_date=start, to_date=start+timedelta(hours=2),
                  title='Трибьют Queen', main_category_id=1,
                  score_breakdown={'total': 96, 'rating_adjustment': 3, 'editorial': {'score': 80}}),
    ]
    plan = crud._channel_schedule_plan(rows, [(-1, -1, time(13))],
                                      {'protect_first': 0, 'horizon_days': 1, 'editorial_slots': True}, now)
    assert [event['id'] for event in plan['assignments']] == [8052]
    assert {event['id']: event['status'] for event in plan['changes']} == {8051: 'OnlyApi', 8053: 'OnlyApi'}


def test_digest_records_provenance_without_overriding_manual_choice(db_session_fixture):
    row = event_row(9001, score_breakdown={'manual_transfer': {'target': 'ReadyToPost'}})
    db_session_fixture.add(row); db_session_fixture.commit()
    result = crud.mark_events_as_digested(db=db_session_fixture, event_ids=[row.id], post_url='https://t.me/test/1')
    assert result['moved'] == 0
    assert row.status == 'ReadyToPost'
    assert row.score_breakdown['publications'] == [{'kind': 'digest', 'url': 'https://t.me/test/1'}]


def test_individual_publication_blocks_later_return(db_session_fixture):
    row = event_row(9002)
    db_session_fixture.add(row); db_session_fixture.commit()
    crud.set_post_url(db=db_session_fixture, event_id=row.event_id, post_url='https://t.me/test/2')
    assert row.score_breakdown['publications'][0]['kind'] == 'individual'


@pytest.mark.parametrize('conflict', [False, True])
def test_scheduled_digest_allows_individual_post_unless_facts_conflict(monkeypatch, db_session_fixture, conflict):
    breakdown = {'publications': [{'kind': 'individual', 'url': 'https://t.me/test/42'}]}
    if conflict:
        breakdown['fact_check'] = {'status': 'conflict'}
    row = event_row(42, status='Posted', post_url='https://t.me/test/42',
                    post_date=datetime.now(timezone.utc), score_breakdown=breakdown)
    db_session_fixture.add(row)
    db_session_fixture.commit()
    get_conflicts = crud.get_source_conflict_ids
    monkeypatch.setattr(
        crud, 'get_source_conflict_ids', lambda ids: get_conflicts(db=db_session_fixture, event_ids=ids),
    )
    monkeypatch.setattr(services.crud, 'get_schedule_by_id', lambda _id: {
        'scheduled_time': datetime.now(timezone.utc), 'generated_post_id': 2,
        'platform': 'telegram', 'is_posted': False,
    })
    monkeypatch.setattr(services.crud, 'get_generated_post_by_id', lambda _id: {'content': 'Текст'})
    monkeypatch.setattr(services.Posting, '_selection_settings', lambda *_: {
        'is_theme': True, 'posted_ids': [42], 'shown_ids': [42],
    })
    hold = Mock()
    monkeypatch.setattr(services.crud, 'hold_schedule_for_review', hold)
    result = services.Posting(logging.getLogger(__name__)).schedule_posting(1)
    if conflict:
        blocks = {42: 'факты расходятся с источником'}
        assert result == {'platform': 'telegram', 'editorial_hold': blocks}
        hold.assert_called_once_with(1, blocks)
    else:
        assert result['text'] == 'Текст'
        assert result['mark_event_ids'] == [42]
        hold.assert_not_called()


def test_manual_source_recheck_in_kazan(monkeypatch):
    from unittest.mock import Mock
    from davai_s_nami_bot import celery_tasks
    from davai_s_nami_bot.city_context import use_city

    url = 'https://tatmuseum.ru/events/exhibition/'
    excerpt = 'Место проведения: Национальный музей.'
    source = Mock(return_value=(excerpt, None))
    prepare = Mock(return_value={})
    monkeypatch.setattr(celery_tasks, 'editorial_source_context', source)
    monkeypatch.setattr(celery_tasks, 'AIHelper', Mock(return_value=Mock(new_event_data=prepare)))
    with use_city('kzn'):
        celery_tasks.ai_update_event.run({'url': url}, verify_source=True)
    source.assert_called_once_with(url, {'url': url})
    prepare.assert_called_once_with({'url': url, 'source_page_excerpt': excerpt})


def test_capacity_routing_respects_manual_marker(db_session_fixture):
    row = event_row(9003, score=1, score_breakdown={'manual_transfer': None})
    db_session_fixture.add(row); db_session_fixture.commit()
    assert crud.route_events_to_api(db=db_session_fixture, min_channel_queue=0) == []
    assert row.status == 'ReadyToPost'


def test_rebalance_dry_run_and_real_slot_selection(db_session_fixture, monkeypatch):
    anchor = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    incumbent = event_row(9010, score=60, from_date=anchor+timedelta(days=1, hours=12),
                          to_date=anchor+timedelta(days=1, hours=14))
    candidate = event_row(9011, status='OnlyApi', score=90,
                          score_breakdown={'editorial': {'score': 95}, 'routing': {'reason': 'capacity'}})
    db_session_fixture.add_all([incumbent, candidate]); db_session_fixture.commit()
    monkeypatch.setattr(crud, 'get_posting_slots', lambda **kw: [(0, 6, time(13))])
    monkeypatch.setattr(crud, 'find_embedding_duplicate', lambda **kw: None)
    cfg = {'protect_first': 0, 'horizon_days': 1}
    class Morning(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0)
    monkeypatch.setattr(crud, 'datetime', Morning)
    monkeypatch.setattr(crud.settings, 'timezone', 'Europe/Moscow', raising=False)
    result = crud.rebalance_channel_queue(db=db_session_fixture, cfg=cfg, dry_run=True)
    assert incumbent.status == 'ReadyToPost' and candidate.status == 'OnlyApi'
    assert result['changes']
    result = crud.rebalance_channel_queue(db=db_session_fixture, cfg=cfg, dry_run=False)
    assert candidate.status == 'ReadyToPost'
    assert incumbent.status == 'OnlyApi'
    assert candidate.post_date < candidate.from_date


@pytest.mark.parametrize('status,score,editorial,publications,expected', [
    ('OnlyApi', 90, 74, [], False),
    ('OnlyApi', 74, 90, [], False),
    ('Posted', 80, 89, [{'kind': 'digest'}], False),
    ('Posted', 79, 90, [{'kind': 'digest'}], False),
    ('Posted', 80, 90, [{'kind': 'digest'}], True),
    ('Posted', 90, 100, [{'kind': 'digest'}, {'kind': 'legacy_unknown'}], False),
])
def test_quality_thresholds_and_unknown_publication(status, score, editorial, publications, expected):
    bd = {'editorial': {'score': editorial}, 'routing': {'reason': 'capacity'}, 'publications': publications}
    assert can_return_to_channel(status, score, bd) is expected

def _bremen_fixture(**changes):
    return {
        "@type": "MusicEvent", "name": "Песни Бременских музыкантов",
        "startDate": "2027-01-07T11:00:00+03:00", "duration": "PT1H",
        "location": {"@type": "Place", "name": "Филармония"},
        **changes,
    }


def _bremen_event():
    return dict(title="🎶 Песни Бременских музыкантов", url="https://tatfil.ru/event/bremen/",
                from_date="2027-01-07T11:00:00+03:00", to_date="2027-01-07T14:00:00+03:00",
                address="Филармония, Павлюхина 73")


def _event_html(*sessions):
    return '<script type="application/ld+json">' + json.dumps(list(sessions)) + '</script>'


def test_verified_end_persists_only_for_same_occurrence(monkeypatch, db_session_fixture):
    from davai_s_nami_bot import celery_tasks
    from davai_s_nami_bot.helper.ai import url_event_extractor

    old = _bremen_event()
    other = _bremen_fixture(startDate="2027-02-13T11:00:00+03:00")
    source = Mock(return_value=(old["url"], _event_html(other, _bremen_fixture())))
    monkeypatch.setattr(url_event_extractor, 'fetch_page', source)
    def prepare(event):
        assert event['to_date'] == "2027-01-07T12:00:00+03:00"
        return merge_editorial_result(event, {'prepared_text': 'Начало в 11:00', 'from_date': '2099-01-01',
                    'fact_check': {'status': 'ok', 'reason': 'Сеанс подтверждён.'}})
    monkeypatch.setattr(celery_tasks, 'AIHelper', Mock(return_value=Mock(new_event_data=prepare)))
    result = celery_tasks.ai_update_event.run(old, verify_source=True)
    assert source.call_count == 1
    proof = result.pop('_verified_session_end')
    row = event_row(3001, url=old['url'], from_date=datetime.fromisoformat(old['from_date']),
                    to_date=datetime.fromisoformat(old['to_date']))
    db_session_fixture.add(row); db_session_fixture.commit()
    assert crud.update_approved_event(db=db_session_fixture, event_id=row.id, new_event_data=result,
                                      verified_end=proof)
    db_session_fixture.commit(); db_session_fixture.refresh(row)
    assert row.from_date.hour == 11 and row.to_date.hour == 12
    assert row.score_breakdown['fact_check']['correction']['evidence'] == 'schema.org/Event'
    assert not crud.update_approved_event(db=db_session_fixture, event_id=row.id, new_event_data=result,
                                          verified_end=proof)  # stale/replayed proof
    assert row.to_date.hour == 12


@pytest.mark.parametrize('sessions', [
    [],
    [_bremen_fixture(startDate="2027-02-13T11:00:00+03:00")],
    [_bremen_fixture(), _bremen_fixture(duration='PT2H')],
    [_bremen_fixture(endDate='2027-01-07T15:00:00+03:00')],
    [_bremen_fixture(duration=None, endDate='2027-01-07')],
    [_bremen_fixture(eventStatus='https://schema.org/EventCancelled')],
    [_bremen_fixture(location={'name':'Другая площадка'})],
])
def test_ambiguous_or_unverified_session_never_changes_dates(sessions):
    from davai_s_nami_bot.helper.page_event import verified_session_end
    assert verified_session_end(_bremen_event(), _event_html(*sessions)) is None


def test_model_cannot_supply_timing_proof():
    assert '_verified_session_end' not in merge_editorial_result({}, {
        'prepared_text': 'Fake', '_verified_session_end': {'end': '2099-01-01'}
    })


def test_old_conflict_gets_only_one_existing_retry_slot(db_session_fixture):
    future = datetime.now(timezone.utc) + timedelta(days=3)
    old_check = {'fact_check': {'status': 'conflict', 'reason': 'сеанс'}}
    for i in range(3):
        db_session_fixture.add(event_row(3080+i, url='https://tatfil.ru/concert/',
            score_breakdown=old_check, from_date=future, to_date=future+timedelta(hours=1)))
    db_session_fixture.commit()
    for expected in (3080,3081,3082):
        rows = crud.get_channel_editorial_backfill(db=db_session_fixture, limit=2)
        assert [row['id'] for row in rows] == [expected]
        assert rows[0]['score_breakdown']['fact_check']['status'] == 'conflict'
        db_session_fixture.commit()  # Next Beat tick opens a new transaction.
    assert crud.get_channel_editorial_backfill(db=db_session_fixture, limit=2) == []

def test_yandex_midnight_placeholder_needs_exact_single_session():
    from davai_s_nami_bot.helper.page_event import verified_session_end
    card = {**_bremen_event(), 'url': 'https://afisha.yandex.ru/kazan/concert/bremen'}
    placeholder = _bremen_fixture(startDate='2027-01-06T21:00:00Z', endDate='2027-01-06T21:00:00Z',
                                  url=card['url'])
    session = '2027-01-07T11:00:00'
    def html(starts, sessions, multi=False, other_ld=False, url=None):
        records = [{'isMultiSession':multi,'regularity':{'singleShowtime':s}} for s in starts]
        records += [{'__typename':'ScheduleSession','datetime':s} for s in sessions]
        ld = {**placeholder, 'url': url or card['url']}
        return (_event_html(*([ld, _bremen_fixture(name='Другой зал')] if other_ld else [ld])) +
                "<script>window['__APOLLO_STATE__'] = " + json.dumps({'nested': records}) + ";</script>")
    assert verified_session_end(card, html([session], [session]))['end'] == '2027-01-07T12:00:00+03:00'
    assert verified_session_end(card, html([session], [session, '2027-02-13T18:00:00'])) is None
    assert verified_session_end(card, html([session], [session], multi=True)) is None
    assert verified_session_end(card, html([session, session], [session])) is None
    assert verified_session_end(card, html([session], [session], other_ld=True)) is None
    assert verified_session_end(card, html([session], [session], url='https://afisha.yandex.ru/other')) is None
    assert verified_session_end(card, html([session], [])) is None
