import json
from unittest.mock import Mock

import pytest

from davai_s_nami_bot.content_generator import theme_post


@pytest.fixture
def review_setup(monkeypatch):
    monkeypatch.setattr(theme_post.settings, 'content_generator', {
        'theme_review_enabled': True,
    })
    monkeypatch.setattr(theme_post.dsn_crud, 'get_source_conflict_ids', lambda ids: set())
    events = [
        {'id': 101, 'title': 'Первое', 'full_text': 'Описание', 'score': 95},
        {'id': 102, 'title': 'Второе', 'full_text': 'Другое описание', 'score': 65},
        {'id': 103, 'title': 'Третье', 'full_text': 'Ещё описание', 'score': 80},
    ]
    return events


def _response(rows, finish='stop'):
    if finish != 'stop':
        return ValueError('incomplete AI response')
    return json.dumps({'events': rows})


def _mock_review(monkeypatch, result):
    generate = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    monkeypatch.setattr(theme_post, 'AIHelper', lambda *args, **kwargs: type('Helper', (), {
        'generate_text': staticmethod(generate),
    })())
    return generate


def test_semantic_review_removes_no_and_prioritizes_yes(review_setup, monkeypatch):
    call = _mock_review(monkeypatch, _response([
        {'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'unsure'}, {'ref': 3, 'fit': 'yes'},
    ]))
    result = theme_post._review_theme_pool(
        {'name': 'Тихий вечер'}, {'semantic_query': 'камерный концерт'}, review_setup,
    )
    assert [event['id'] for event in result] == [103, 102]
    prompt = call.call_args.args[1]
    assert 'камерный концерт' in prompt
    assert '101' not in prompt and 'score' not in prompt
    assert 'Другое описание' in prompt


def test_feed_review_preserves_model_order_and_does_not_force_yes_first(review_setup, monkeypatch):
    _mock_review(monkeypatch, _response([
        {'ref': 2, 'fit': 'unsure'}, {'ref': 3, 'fit': 'no'}, {'ref': 1, 'fit': 'yes'},
    ]))
    result = theme_post._review_theme_pool(
        {'name': 'Выходные'}, {'semantic_query': 'выходные', 'selection': 'feed'}, review_setup,
    )
    assert [event['id'] for event in result] == [102, 101]


@pytest.mark.parametrize('city,source_url', [
    ('spb', 'https://sevcableport.ru/afisha/'),
    ('kzn', 'https://kazan-kremlin.ru/events/'),
])
def test_fact_review_reuses_batch_and_limits_source_fetches(review_setup, monkeypatch, city, source_url):
    monkeypatch.setattr(theme_post.city_context, 'current_city', lambda: city)
    for event in review_setup:
        event['url'] = f'{source_url}{event["id"]}'
    source = Mock(return_value='Открыто для посещения с 19 декабря.')
    monkeypatch.setattr(theme_post, 'editorial_source_excerpt', source)
    call = _mock_review(monkeypatch, _response([
        {'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'yes'}, {'ref': 3, 'fit': 'yes'},
    ]))
    result = theme_post._review_theme_pool({'name': 'Кожевенная'}, {}, review_setup)
    assert [e['id'] for e in result] == [102, 103]
    assert source.call_count == 2
    call.assert_called_once()
    assert 'Открыто для посещения с 19 декабря' in call.call_args.args[1]


@pytest.mark.parametrize('rows,finish', [
    ([{'ref': 1, 'fit': 'no'}], 'stop'),
    ([{'ref': 1, 'fit': 'no'}, {'ref': 1, 'fit': 'yes'}, {'ref': 3, 'fit': 'yes'}], 'stop'),
    ([{'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'bad'}, {'ref': 3, 'fit': 'yes'}], 'stop'),
    ([{'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'yes'}, {'ref': 3, 'fit': 'yes'}], 'length'),
])
def test_incomplete_or_invalid_review_fails_closed(review_setup, monkeypatch, rows, finish):
    _mock_review(monkeypatch, _response(rows, finish))
    assert theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup) is None


def test_per_theme_disable_leaves_original_pool(review_setup, monkeypatch):
    call = Mock(side_effect=AssertionError('must not call AI'))
    monkeypatch.setattr(theme_post, 'AIHelper', call)
    assert theme_post._review_theme_pool({'name': 'Тема'}, {'review_enabled': False}, review_setup) is review_setup


def test_unreviewed_pool_is_never_saved(review_setup, monkeypatch):
    monkeypatch.setattr(theme_post.crud, 'get_filter_set_by_id', lambda _: {
        'id': 1, 'name': 'Тихий вечер', 'filter_params': {'semantic_query': 'тихий вечер'},
    })
    monkeypatch.setattr(theme_post.crud, 'get_recently_used_event_ids', lambda **kwargs: set())
    monkeypatch.setattr(theme_post, '_blocked_places', lambda params: set())
    monkeypatch.setattr(theme_post, 'select_theme_events', lambda *args, **kwargs: (review_setup[:2], review_setup))
    monkeypatch.setattr(theme_post, '_review_theme_pool', lambda *args: None)
    save = Mock(side_effect=AssertionError('must not save without review'))
    monkeypatch.setattr(theme_post.crud, 'create_event_selection', save)
    result = theme_post.build_theme_post(filter_set_id=1)
    assert result['status'] == 'theme_review_failed'
    save.assert_not_called()


def test_rejected_events_are_excluded_from_saved_selection_and_post(review_setup, monkeypatch):
    params = {
        'semantic_query': 'тихий вечер', 'format': 'rich', 'shown': 2,
        'tail': 1, 'min_events': 1, 'min_total': 1,
    }
    monkeypatch.setattr(theme_post.crud, 'get_filter_set_by_id', lambda _: {
        'id': 1, 'name': 'Тихий вечер', 'filter_params': params,
    })
    monkeypatch.setattr(theme_post.crud, 'get_recently_used_event_ids', lambda **kwargs: set())
    monkeypatch.setattr(theme_post, '_blocked_places', lambda params: set())
    monkeypatch.setattr(theme_post, 'select_theme_events', lambda *args, **kwargs: (review_setup[:2], review_setup))
    monkeypatch.setattr(theme_post, '_review_theme_pool', lambda *args: review_setup[1:])
    monkeypatch.setattr(theme_post, '_pick_shown_fresh', lambda pool, params: (pool[:2], pool))
    monkeypatch.setattr(theme_post, '_prepare_named_events', lambda shown, tail, params: (shown, tail))
    monkeypatch.setattr(theme_post, '_recent_intros', lambda: [])
    monkeypatch.setattr(theme_post, 'theme_webapp_url', lambda *args: '')
    monkeypatch.setattr(theme_post.crud, 'create_event_selection', lambda *args: {'id': 55})
    save = Mock()
    monkeypatch.setattr(theme_post.crud, 'add_selected_events', save)
    render = Mock(return_value=('Текст', [], review_setup[1:]))
    monkeypatch.setattr(theme_post, 'render_rich_post', render)
    monkeypatch.setattr(theme_post, '_post_buttons', lambda *args: [])
    monkeypatch.setattr(theme_post, '_finish_theme_post', lambda **kwargs: kwargs['result_base'])

    result = theme_post.build_theme_post(filter_set_id=1)

    assert result['status'] == 'ok'
    assert [event['id'] for event in save.call_args.args[1]] == [102, 103]
    assert [event['id'] for event in render.call_args.args[3]] == [102, 103]
    assert 101 not in result['shown_ids']


def test_other_cities_are_not_enabled_by_default(review_setup, monkeypatch):
    monkeypatch.setattr(theme_post.settings, 'content_generator', {})
    monkeypatch.setattr(theme_post.city_context, 'current_city', lambda: 'kzn')
    call = Mock(side_effect=AssertionError('must not call AI'))
    monkeypatch.setattr(theme_post, 'AIHelper', call)
    assert theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup) is review_setup


def test_provider_error_stops_review(review_setup, monkeypatch):
    _mock_review(monkeypatch, TimeoutError('test'))
    assert theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup) is None


def test_prose_prompt_does_not_request_tail_events():
    from davai_s_nami_bot.content_generator import theme_prompts

    prompt = theme_prompts.prose_contract(
        'Тихий вечер', [{'id': 1, 'title': 'Основное'}], 500, 320,
        also=[{'id': 2, 'title': 'Только в списке'}],
    )
    assert 'Основное' in prompt
    assert 'Только в списке' not in prompt
    assert 'остальные будут добавлены отдельно' in prompt


@pytest.mark.parametrize(('provider', 'model_name'), [
    ('openai', 'gpt-6.2-sol'),
    ('gemini', 'gemini-test-model'),
])
def test_review_uses_digest_provider_and_model_from_parameters(
    review_setup, monkeypatch, provider, model_name,
):
    from types import SimpleNamespace
    from davai_s_nami_bot.helper import ai_helper

    class Parameters:
        def task_parameter(self, key, task=None):
            assert task == 'digest'
            return {'ai_model': provider, f'{provider}_model': model_name}.get(key)

        def site_parameters(self, key, last=0):
            return None

    monkeypatch.setattr(ai_helper, 'DSNParameters', Parameters)
    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content=_response([
            {'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'yes'}, {'ref': 3, 'fit': 'unsure'},
        ])),
    )], usage=None)
    completion = Mock(return_value=response)
    monkeypatch.setattr(ai_helper, 'create_chat_completion', completion)

    result = theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup)

    assert [event['id'] for event in result] == [102, 103]
    assert completion.call_args.args[1] == model_name


def test_shared_helper_rejects_truncated_review_response(monkeypatch):
    from types import SimpleNamespace
    from davai_s_nami_bot.helper import ai_helper

    helper = ai_helper.AIHelper.__new__(ai_helper.AIHelper)
    model = SimpleNamespace(client=object(), openai_model='gpt-6.2-sol', reasoning_effort='low')
    helper.current_model = model
    helper.current_model_index = 0
    helper.models = [('openai', model)]
    monkeypatch.setattr(ai_helper, 'create_chat_completion', Mock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(finish_reason='length', message=SimpleNamespace(content='{}'))],
        usage=None,
    )))
    with pytest.raises(ValueError, match='incomplete AI response'):
        helper.generate_text('system', 'prompt', require_complete=True)


def test_review_uses_perplexity_digest_model(review_setup, monkeypatch):
    from types import SimpleNamespace
    from davai_s_nami_bot.helper import ai_helper
    from davai_s_nami_bot.helper.ai import perplexity_helper

    class Parameters:
        def task_parameter(self, key, task=None):
            return {'ai_model': 'perplexity', 'perplexity_model': 'sonar-test'}.get(key)

        def site_parameters(self, key, last=0):
            return None

    monkeypatch.setattr(ai_helper, 'DSNParameters', Parameters)
    http_response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {'choices': [{'finish_reason': 'stop', 'message': {'content': _response([
            {'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'yes'}, {'ref': 3, 'fit': 'unsure'},
        ])}}]},
    )
    post = Mock(return_value=http_response)
    monkeypatch.setattr(perplexity_helper.requests, 'post', post)

    result = theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup)

    assert [event['id'] for event in result] == [102, 103]
    assert post.call_args.kwargs['json']['model'] == 'sonar-test'
    assert post.call_args.kwargs['timeout'] == 75


def test_review_uses_claude_digest_model(review_setup, monkeypatch):
    from types import SimpleNamespace
    from davai_s_nami_bot.helper import ai_helper
    from davai_s_nami_bot.helper.ai import claude_helper

    class Parameters:
        def task_parameter(self, key, task=None):
            return {'ai_model': 'claude', 'claude_model': 'claude-test'}.get(key)

        def site_parameters(self, key, last=0):
            return None

    monkeypatch.setattr(ai_helper, 'DSNParameters', Parameters)
    message = SimpleNamespace(
        stop_reason='end_turn', usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        content=[SimpleNamespace(text=_response([
            {'ref': 1, 'fit': 'no'}, {'ref': 2, 'fit': 'yes'}, {'ref': 3, 'fit': 'unsure'},
        ]))],
    )
    create = Mock(return_value=message)
    monkeypatch.setattr(claude_helper, 'Anthropic', lambda: SimpleNamespace(
        messages=SimpleNamespace(create=create),
    ))

    result = theme_post._review_theme_pool({'name': 'Тема'}, {}, review_setup)

    assert [event['id'] for event in result] == [102, 103]
    assert create.call_args.kwargs['model'] == 'claude-test'


def test_final_fact_review_checks_all_named_sources_including_telegram(review_setup, monkeypatch):
    for event in review_setup:
        event["url"] = f"https://afisha.yandex.ru/event/{event['id']}"
        event["price_int"] = 500
    review_setup.append({"id": 104, "source": "telegram", "title": "Локальная лекция",
                         "url": "https://t.me/venue/1", "full_text": "<b>2 января</b> в 14:30"})
    source = Mock(return_value="Сеанс 2 января в 12:00")
    monkeypatch.setattr(theme_post, "editorial_source_excerpt", source)
    call = _mock_review(monkeypatch, _response([
        {"ref": 4, "fit": "yes"}, {"ref": 3, "fit": "unsure"},
        {"ref": 2, "fit": "no"}, {"ref": 1, "fit": "yes"},
    ]))
    result = theme_post._review_theme_pool({"name": "Выходные"}, {}, review_setup, True)
    assert [e["id"] for e in result] == [101, 103, 104]
    assert source.call_count == 3
    prompt = call.call_args.args[1]
    assert "именно тот сеанс" in prompt
    assert "2 января  в 14:30" in prompt or "2 января в 14:30" in prompt

def test_final_fact_review_missing_source_does_not_claim_verification(review_setup, monkeypatch):
    for event in review_setup:
        event["url"] = "https://afisha.yandex.ru/event/123"
    monkeypatch.setattr(theme_post, "editorial_source_excerpt", lambda url: "")
    ai = Mock(side_effect=AssertionError("no evidence, no extra AI call"))
    monkeypatch.setattr(theme_post, "AIHelper", ai)
    assert theme_post._review_theme_pool({"name": "Выходные"}, {}, review_setup, True) is review_setup
    ai.assert_not_called()


def test_final_conflict_is_not_saved_in_digest_pool(review_setup, monkeypatch):
    for event in review_setup:
        event["url"] = f"https://afisha.yandex.ru/event/{event['id']}"
    params = {"semantic_query": "выходные", "format": "rich", "shown": 2,
              "tail": 1, "min_events": 1, "min_total": 1}
    monkeypatch.setattr(theme_post.crud, "get_filter_set_by_id", lambda _: {
        "id": 1, "name": "Выходные", "filter_params": params,
    })
    monkeypatch.setattr(theme_post.crud, "get_recently_used_event_ids", lambda **kwargs: set())
    monkeypatch.setattr(theme_post, "_blocked_places", lambda params: set())
    monkeypatch.setattr(theme_post, "select_theme_events",
                        lambda *args, **kwargs: (review_setup[:2], review_setup))
    def review(filter_set, params, pool, verify_named=False):
        return [event for event in pool if event["id"] != 102] if verify_named else pool
    monkeypatch.setattr(theme_post, "_review_theme_pool", review)
    monkeypatch.setattr(theme_post, "_prepare_named_events", lambda shown, tail, params: (shown, tail))
    monkeypatch.setattr(theme_post, "_recent_intros", lambda: [])
    monkeypatch.setattr(theme_post, "theme_webapp_url", lambda *args: "")
    monkeypatch.setattr(theme_post.crud, "create_event_selection", lambda *args: {"id": 55})
    save = Mock()
    monkeypatch.setattr(theme_post.crud, "add_selected_events", save)
    render = Mock(return_value=("Текст", [], [review_setup[0], review_setup[2]]))
    monkeypatch.setattr(theme_post, "render_rich_post", render)
    monkeypatch.setattr(theme_post, "_post_buttons", lambda *args: [])
    monkeypatch.setattr(theme_post, "_finish_theme_post", lambda **kwargs: kwargs["result_base"])
    result = theme_post.build_theme_post(filter_set_id=1)
    assert result["status"] == "ok"
    assert 102 not in result["shown_ids"]
    assert [event["id"] for event in save.call_args.args[1]] == [101, 103]
    assert 102 not in [event["id"] for event in render.call_args.args[3] + render.call_args.args[4]]

def test_digest_prep_uses_source_and_drops_conflict(monkeypatch):
    from datetime import datetime
    from unittest.mock import Mock
    from davai_s_nami_bot.content_generator import theme_post
    from davai_s_nami_bot import celery_tasks
    shown = [{"id": 1, "from_date": datetime(2027, 1, 2, 14)},
             {"id": 2, "from_date": datetime(2027, 1, 2, 15)}]
    fresh = dict(shown[0], from_date=datetime(2027, 1, 3, 14), address="Updated",
                 to_date=datetime(2027, 1, 3, 15))
    monkeypatch.setattr(theme_post.dsn_crud, "get_unprepared_events_by_ids",
                        lambda ids, only_unprepared=True: shown if only_unprepared else [fresh])
    prepare = Mock(side_effect=lambda row, **kw: row)
    monkeypatch.setattr(celery_tasks.ai_update_event, "run", prepare)
    monkeypatch.setattr(celery_tasks, "update_event", lambda data, eid:
                        {"event_id": eid} if eid == 1 else {"event_id": eid, "message": "source_conflict"})
    out, _ = theme_post._prepare_named_events(shown, [], {"prepare_in_post": 2})
    assert prepare.call_count == 2
    assert prepare.call_args.kwargs == {"task": "api", "verify_source": True}
    assert [e["id"] for e in out] == [1]
    assert out[0]["address"] == "Updated"
    assert out[0]["from_date"].day == 3
    assert out[0]["to_date"].hour == 15


def test_editorial_review_prefers_distinctive_and_skips_filler(review_setup, monkeypatch):
    call = _mock_review(monkeypatch, _response([
        {"ref": 1, "fit": "yes", "priority": "low"},
        {"ref": 2, "fit": "yes", "priority": "normal"},
        {"ref": 3, "fit": "yes", "priority": "high"},
    ]))
    result = theme_post._review_theme_pool(
        {"name": "Выходные"}, {"selection": "feed"}, review_setup,
    )
    assert [row["id"] for row in result] == [103, 102]
    assert "кавер/трибьют" in call.call_args.args[1]
    assert "Лучше короткая сильная подборка" in call.call_args.args[1]


def test_broad_digest_can_be_shorter_but_theme_minimum_preserved():
    fs = {"name": "Выходные", "filter_params": {
        "selection": "feed", "min_events": 5, "min_total": 6, "shown": 14,
    }}
    params = theme_post._theme_params(fs)
    assert params["shown"] == 14
    assert theme_post._enough_events([{}, {}, {}], [], params)
    assert not theme_post._enough_events([{}, {}], [], params)
    fs["filter_params"]["selection"] = "semantic"
    assert not theme_post._enough_events([{}, {}, {}], [], theme_post._theme_params(fs))


def test_weekend_title_override_expires_and_does_not_change_window():
    from datetime import date
    fs = {"id": 11, "name": "Выходные", "filter_params": {
        "selection": "feed", "range": "this_weekend",
        "seasonal_title": {"from": "2026-12-31", "to": "2027-01-10", "name": "Каникулы"},
    }}
    params = theme_post._theme_params(fs)
    for publication, expected_window in (
        (date(2026, 12, 31), (date(2027, 1, 2), date(2027, 1, 3))),
        (date(2027, 1, 7), (date(2027, 1, 9), date(2027, 1, 10))),
    ):
        assert theme_post.window_for(params, publication) == expected_window
        display = theme_post._seasonal_theme_title(fs, params, publication)
        assert display["name"] == "Каникулы"
        assert display["id"] == 11 and fs["name"] == "Выходные"
    assert theme_post._seasonal_theme_title(fs, params, date(2027, 1, 14)) is fs
    assert theme_post._seasonal_theme_title(fs, params, date(2026, 12, 24)) is fs
