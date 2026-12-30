import datetime, json, os, re, traceback
from hashlib import blake2s
import pytz
import requests
from bs4 import BeautifulSoup
from anthropic import APIStatusError as AnthropicAPIStatusError
from openai import OpenAIError

from davai_s_nami_bot.celery_app import celery_app, redis_client
from celery import chain, chord
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import task_postrun, task_prerun

from datetime import datetime, time, timedelta, timezone

from .pydantic_models import EventRequestParameters, PlaceRequestParameters

from . import city as city_module
from . import city_context
from . import crud
from . import clients
from . import events_new as events
from . import utils
from . import dsn_site
from . import dsn_site_session
from .datetime_utils import get_msk_today, STRFTIME
from .logger import get_logger, LOG_FILE, log_task

from .helper.ai_helper import AIHelper

# from .helper.open_ai_event_moderator import OpenAIEventModerator as EventModerator
# from .helper.claude_event_moderator import ClaudeEventModerator as EventModerator
# from .helper.ai.perplexity_event_moderator import PerplexityEventModerator as EventModerator
from .helper.ai.gemini_event_moderator import GeminiEventModerator as EventModerator
from .helper.ai.query_analyzer import QueryAnalyzer, format_date_range_ru
from .helper.ai.raw_text_event_extractor import RawTextEventExtractor
from .helper.ai.url_event_extractor import UrlEventExtractor, editorial_source_context, fetch_page
from .helper.dsn_parameters import DSNParameters, fetch_and_store_parameters
from .helper.markdown_v2 import escape_v2, escape_v2_url
from .helper.embeddings import (
    EmbeddingClient,
    build_embedding_input,
    current_embedding_model_label,
)
from .settings.settings_loader import settings
from .scoring import has_source_conflict

from .content_generator.services import GeneratorPost, Posting
from .content_generator import crud as cg_crud
from .content_generator import theme_post
from .content_generator import themes

log = get_logger(__file__)
dev_channel = clients.DevClient()

CHANNEL_LINK = os.getenv('CHANNEL_LINK')


@celery_app.task(soft_time_limit=540, time_limit=600)
def geocode_places(limit=200, force_retry=False):
    """Geocode a bounded batch of places in the current city."""
    from .database.database_orm import get_db_session
    from .helper.geo import GeoClient, GeocodingError
    from .helper.geo.places import geocode_missing_places

    city = city_context.current_city()
    lock = redis_client.lock(f'place-geocoding:{city}', timeout=660, blocking_timeout=0)
    try:
        acquired = lock.acquire(blocking=False)
    except Exception:
        log.warning('Place geocoding skipped: Redis unavailable for %s', city)
        return {'error': 'redis_unavailable'}
    if not acquired:
        return {'skipped': 'already_running'}
    try:
        try:
            client = GeoClient()
        except GeocodingError:
            log.warning('Place geocoding provider is not configured for %s', city)
            return {'error': 'provider_unavailable'}
        with get_db_session() as db:
            result = geocode_missing_places(db, client, limit=limit, force_retry=force_retry)
        log.info('Place geocoding %s: %s', city, result)
        return result
    finally:
        try:
            lock.release()
        except Exception:
            log.warning('Place geocoding lock release failed for %s', city)


# --- Daily-task catch-up tracking ----------------------------------------
# Beat may miss a cron slot if the container restarts; missed firings are not
# backfilled. We mark each tracked task after it finishes (success OR failure)
# so `catch_up_daily_tasks` can re-queue only the ones that never started.

_DAILY_MARKER_PREFIX = 'dsn:daily_task:'
_DAILY_MARKER_TTL = 36 * 3600
_CATCH_UP_GRACE = timedelta(minutes=10)


def _daily_task_schedule():
    """List of (task_name, hour_msk, minute_msk, weekdays_iso_or_None, kwargs).

    Keep in sync with beat_schedules in celery_app.py.
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    schedule = [
        ('davai_s_nami_bot.celery_tasks.full_update', 4, 40, None, {}),
        ('davai_s_nami_bot.celery_tasks.auto_promote_by_score',
         5, 0, None, settings.auto_promote_kwargs()),
        ('davai_s_nami_bot.celery_tasks.auto_moderate_mid_score_events',
         5, 10, {1, 3, 5}, {'min_score': 40, 'max_score': 69,
                          'sample_size': settings.auto_moderate_sample_size}),
        ('davai_s_nami_bot.celery_tasks.embed_unembedded_events',
         5, 45, None, {'limit': 100, 'table': 'both'}),
        ('davai_s_nami_bot.celery_tasks.dedupe_channel_queue',
         5, 50, None, {}),
    ]
    from davai_s_nami_bot.celery_app import telegram_collection_enabled

    if telegram_collection_enabled():
        schedule.append((
            "davai_s_nami_bot.celery_tasks.collect_telegram_candidates",
            11, 0, None, {},
        ))
    if (settings.route_unschedulable or {}).get('enabled'):
        schedule.append(('davai_s_nami_bot.celery_tasks.route_unschedulable_events',
                         6, 10, None, {}))
    if (settings.auto_route_to_api or {}).get('enabled'):
        schedule.append((
            'davai_s_nami_bot.celery_tasks.auto_route_to_api',
            5, 15, None, {},
        ))
    if settings.prepare_events_limit > 0:
        schedule.append((
            'davai_s_nami_bot.celery_tasks.prepare_unprepared_events',
            5, 25, None, {'limit': settings.prepare_events_limit},
        ))
    return [_shift_for_city(row) for row in schedule]


def _shift_for_city(row):
    """Move a row by the current city's beat offset (see celery_app._shift)."""
    from davai_s_nami_bot.settings.settings_loader import settings

    offset = settings.beat_offset_minutes()
    if not offset:
        return row
    task_name, hour, minute, weekdays, kwargs = row
    total = (hour * 60 + minute + offset) % (24 * 60)
    return task_name, total // 60, total % 60, weekdays, kwargs


def _daily_marker_key(task_name: str, msk_date, city: str = None) -> str:
    city = city or city_context.current_city()
    return f'{_DAILY_MARKER_PREFIX}{city}:{task_name}:{msk_date.isoformat()}'


def _legacy_daily_marker_keys(task_name: str, msk_date, city: str = None) -> list:
    """Marker names written before multicity (default city only)."""
    return [
        f'{_DAILY_MARKER_PREFIX}{name}:{msk_date.isoformat()}'
        for name in city_module.legacy_keys(task_name, city)
    ]


def _signal_city(task):
    """The task's city from its header. Not the context: the receiver that
    leaves the task's city may already have run before ours."""
    from davai_s_nami_bot.celery_app import _task_city

    return _task_city(task) or city_context.DEFAULT_CITY


def _tracked_daily_task_names(city: str = None) -> set:
    try:
        # Postrun city context can already be reset by the Celery signal.
        # Resolve optional tasks (e.g. Telegram) in the task header city.
        with city_context.use_city(city or city_context.current_city()):
            return {row[0] for row in _daily_task_schedule()}
    except Exception:
        log.exception("Failed to build tracked daily task name set")
        return set()


@task_prerun.connect
def _mark_daily_task_started(sender=None, task_id=None, task=None, **kwargs):
    """Set marker BEFORE a tracked daily task runs.

    If the worker dies mid-task (kill -9, OOM, container restart), `task_postrun`
    never fires — but this marker survives, so catch-up will not retry the job.
    Uses NX so we don't clobber a postrun marker on out-of-order signal delivery.
    """
    if task is None or task.name not in _tracked_daily_task_names(_signal_city(task)):
        return
    try:
        today = get_msk_today().date()
        redis_client.set(
            _daily_marker_key(task.name, today, _signal_city(task)),
            'started',
            ex=_DAILY_MARKER_TTL,
            nx=True,
        )
    except Exception:
        log.exception(f"Failed to set daily prerun marker for {task.name}")


@task_postrun.connect
def _record_daily_task_run(sender=None, task_id=None, task=None, state=None, **kwargs):
    """Update marker after a tracked daily task finishes (success or failure).

    Overwrites the `started` marker set by `task_prerun` with the final state,
    purely for visibility — catch-up already skips on any non-empty marker.
    """
    if task is None or task.name not in _tracked_daily_task_names(_signal_city(task)):
        return
    try:
        today = get_msk_today().date()
        redis_client.set(
            _daily_marker_key(task.name, today, _signal_city(task)),
            state or 'ran',
            ex=_DAILY_MARKER_TTL,
        )
    except Exception:
        log.exception(f"Failed to set daily marker for {task.name}")


@celery_app.task
def post_to_telegram():
    log.info(f"Posting event")
    event = None
    try:
        event = dsn_site.next_event_to_channel()
        if event is not None:
            try:
                s3_key = getattr(event, 'image_upload', None)
                image_path = utils.prepare_image(event.image, s3_key=s3_key)
                clients.Clients().send_post(event=event, image_path=image_path)
                log.info("Event was posted")
            except Exception as e:
                # Preserve exception type + full traceback: str(e) alone can be a
                # cryptic value (e.g. a bare "-241") with no way to trace the source.
                error_detail = f"{type(e).__name__}: {e!r}"
                log.error(
                    f"Failed to post event {event.event_id}: {error_detail}\n"
                    f"{traceback.format_exc()}"
                )
                crud.update_event_posting_state(
                    row_id=event.id, status="Error", error_message=error_detail
                )
                log.info(f"Event {event.event_id} marked as Error")
        else:
            log.info("Event not found (or time was changed) or already posted")
    except BaseException as e:
        error_detail = f"{type(e).__name__}: {e!r}"
        log.error(
            f"Task post_to_telegram interrupted: {error_detail}\n"
            f"{traceback.format_exc()}"
        )
        if event is not None:
            crud.update_event_posting_state(
                row_id=event.id, status="Error", error_message=error_detail
            )
            log.info(f"Event {event.event_id} marked as Error (timeout)")
        raise
    finally:
        redis_client.delete(city_module.city_key('posting_event'))
        schedule_posting_tasks.apply_async()
        try:
            dev_channel.send_file(LOG_FILE, mode="r+b", with_remove=True)
        except Exception as e:
            log.error(f"врFailed to send log to dev channel: {e}")


def _digest_post_url(client_post, message):
    """Channel URL of the message just sent, or None when it cannot be built."""
    message_id = None
    if isinstance(message, dict):
        message_id = message.get('message_id')
    else:
        message_id = getattr(message, 'message_id', None)
    link = getattr(client_post, 'channel_link', None)
    if not message_id or not link:
        return None
    return f"{link}/{message_id}"


def _remember_message(schedule_id, client_post, message):
    """Store the sent message id on the schedule."""
    message_id = (
        message.get('message_id') if isinstance(message, dict)
        else getattr(message, 'message_id', None)
    )
    if not message_id:
        return
    try:
        cg_crud.save_schedule_message(
            schedule_id, message_id, _digest_post_url(client_post, message)
        )
    except Exception as e:
        log.error(f"Could not save message id for schedule {schedule_id}: {e}")


def _digest_poll_context(schedule_id):
    """(context, poll config) for a sent digest, or (None, None) without a poll."""
    context = cg_crud.get_digest_poll_context(schedule_id)
    cfg = theme_post.poll_config(context.get('settings')) if context else None
    return (context, cfg) if cfg else (None, None)


def _schedule_digest_poll(schedule_id):
    """Queue the theme's «куда идёте» poll a little after the digest."""
    try:
        context, cfg = _digest_poll_context(schedule_id)
        if not cfg:
            return
        send_digest_poll.apply_async(
            args=[schedule_id], countdown=cfg['delay_minutes'] * 60
        )
        log.info(f"Digest poll for schedule {schedule_id} in {cfg['delay_minutes']} min")
    except Exception as e:
        log.error(f"Could not queue digest poll for schedule {schedule_id}: {e}")


@celery_app.task
def send_digest_poll(schedule_id: int):
    """Send the «куда идёте» poll as a reply to the digest, once."""
    context, cfg = _digest_poll_context(schedule_id)
    if not cfg:
        return {'status': 'no_poll'}
    if context.get('poll_message_id'):
        return {'status': 'already_sent', 'poll_message_id': context['poll_message_id']}
    if not context.get('message_id'):
        return {'status': 'no_message_id'}

    shown = context['settings'].get('shown_ids') or []
    events = cg_crud.get_events_brief(shown)
    for event in events:
        if event.get('from_date'):
            event['from_date'] = (
                event['from_date'].replace(tzinfo=timezone.utc).astimezone(theme_post.MSK_TZ)
            )
    options = themes.poll_options(events, limit=cfg['options'], other=cfg['other'])
    if not options:
        return {'status': 'not_enough_events'}

    client = clients.Telegram()
    destination_id = clients.Telegram.constants['prod']['destination_id']
    message = client.send_poll(
        cfg['question'], options, destination_id=destination_id,
        reply_to=context['message_id'], multiple=cfg['multiple'],
    )
    poll_message_id = getattr(message, 'message_id', None)
    if poll_message_id:
        cg_crud.update_schedule_settings(schedule_id, {'poll_message_id': poll_message_id})
    log.info(f"Digest poll sent for schedule {schedule_id}: {poll_message_id}")
    return {'status': 'sent', 'poll_message_id': poll_message_id, 'options': options}


PINNED_DIGEST_KEY = 'digest_pinned_message_id'  # per city, see city.city_key


@celery_app.task
def pin_digests():
    """Pin a theme's latest digest at its `pin` moment, unpinning the previous one."""
    now = datetime.now(theme_post.MSK_TZ)
    pinned_raw = city_module.get_with_legacy(redis_client, PINNED_DIGEST_KEY)
    pinned = int(pinned_raw) if pinned_raw else None
    client, destination_id = None, None
    done = []

    for filter_set in cg_crud.get_active_filter_sets(filter_type="semantic"):
        pin_cfg = theme_post._theme_params(filter_set).get("pin")
        if not theme_post.pin_is_due(pin_cfg, now):
            continue
        latest = cg_crud.get_latest_posted_digest(
            filter_set["id"], (now - timedelta(days=7)).astimezone(timezone.utc)
        )
        message_id = latest.get("message_id")
        if not message_id or message_id == pinned:
            continue
        if client is None:
            client = clients.Telegram()
            destination_id = clients.Telegram.constants['prod']['destination_id']
        try:
            if pinned:
                try:
                    client.unpin(pinned, destination_id=destination_id)
                except Exception as e:  # already unpinned by hand — not fatal
                    log.warning(f"Could not unpin digest {pinned}: {e}")
            client.pin(message_id, destination_id=destination_id)
        except Exception as e:
            log.error(f"Could not pin digest {message_id} ({filter_set['name']!r}): {e}")
            continue
        redis_client.set(city_module.city_key(PINNED_DIGEST_KEY), message_id)
        pinned = message_id
        done.append({"theme": filter_set["name"], "message_id": message_id})
        log.info(f"Pinned digest {message_id} ({filter_set['name']!r})")
    return {"pinned": done}


def _mark_digested_events(platform, client_post, message, postings):
    """Take the digest's events off the channel queue, pointing them at the post.

    Runs only after a successful send: a draft that never goes out must not cost
    its events their own post. Telegram only — VK has no per-message URL here.
    """
    event_ids = postings.get('mark_event_ids') or []
    if platform != 'telegram' or not event_ids:
        return
    try:
        post_url = _digest_post_url(client_post, message)
        result = crud.mark_events_as_digested(event_ids, post_url)
        log.info(
            f"Digest events: {result['moved']} moved ReadyToPost→OnlyApi, "
            f"{result['skipped']} already elsewhere (url={post_url})"
        )
    except Exception as e:
        log.error(f"Could not mark digested events: {e}")


@celery_app.task
def post_generated_by_schedule(schedule_id: int):
    """Post a generated post for the given schedule id to its platform."""
    log.info(f"Posting generated content for schedule_id={schedule_id}")
    posting_class = Posting(log)
    postings = posting_class.schedule_posting(schedule_id)
    platform = postings.get('platform') if postings else None
    if postings and postings.get('editorial_hold'):
        redis_client.delete(city_module.city_key(f'cg_posting_event:{platform}'))
        return {"status": "editorial_hold", "events": postings['editorial_hold']}
    if postings:
        client_post, destination_id = None, None
        if platform == 'telegram':
            client_post = clients.Telegram()
            destination_id = clients.Telegram.constants['prod']['destination_id']
        elif platform == 'vk':
            client_post = clients.VKRequests()
            destination_id = clients.VKRequests.constants['prod']['destination_id']
        if client_post and not destination_id:
            # Telegram answers "chat not found" to chat_id "None" — say what is missing.
            error = (
                f"no {platform} destination for city {city_context.current_city()!r} "
                f"(city_city channel_id / vk_group_id is empty)"
            )
            log.error(f"Failed to post schedule {schedule_id}: {error}")
            cg_crud.increment_schedule_retry(schedule_id, error_message=error)
            client_post = None
        if client_post:
            try:
                # Buttons are Telegram-only; the VK client has no equivalent.
                extra = (
                    {'buttons': postings.get('buttons')}
                    if platform == 'telegram' and postings.get('buttons')
                    else {}
                )
                if postings.get('format') == 'rich' and platform == 'telegram':
                    message = client_post.send_rich(
                        text=postings['text'],
                        image_paths=postings.get('image_paths'),
                        destination_id=destination_id,
                        **extra,
                    )
                elif postings.get('image_path'):
                    message = client_post.send_image(
                        text=postings['text'], image_path=postings['image_path'],
                        destination_id=destination_id, **extra)
                else:
                    message = client_post.send_text(
                        text=postings['text'], destination_id=destination_id, **extra)
                posting_class.schedule_posted(schedule_id)
                log.info(f"Schedule {schedule_id} marked as posted successfully")
                if platform == 'telegram':
                    _remember_message(schedule_id, client_post, message)
                    _schedule_digest_poll(schedule_id)
                _mark_digested_events(platform, client_post, message, postings)
            except Exception as e:
                log.error(f"Failed to post schedule {schedule_id}: {e}")
                cg_crud.increment_schedule_retry(schedule_id, error_message=str(e))
    else:
        log.info(f"No postings generated for schedule_id={schedule_id}")
    # Clean up Redis so schedule_generated_posting_tasks can reschedule
    if platform:
        redis_client.delete(city_module.city_key(f'cg_posting_event:{platform}'))



SCHEDULED_TASK_ALIVE_STATES = ('PENDING', 'RECEIVED', 'STARTED', 'RETRY')


@celery_app.task
def schedule_posting_tasks():
    log.info("Scheduling posting tasks based on database entries")
    msk_today = get_msk_today()
    event_time = dsn_site.next_posting_time(msk_today)

    redis_key = city_module.migrate_legacy_key(redis_client, 'posting_event')

    if event_time is None or event_time - msk_today > timedelta(hours=1):
        if event_time is None:
            log.info("No events for posting")
        else:
            log.info(f"Next posting at {event_time.strftime('%H:%M')}, too far ahead, skipping")
        # Revoke and clean up any stale scheduled task
        stale_info = redis_client.hgetall(redis_key)
        if stale_info:
            stale_task_id = stale_info.get(b'task_id', b'').decode('utf-8')
            if stale_task_id:
                celery_app.control.revoke(stale_task_id, terminate=False)
                log.info(f"Revoked stale task {stale_task_id}")
            redis_client.delete(redis_key)
        return
    event_time_str = event_time.strftime('%Y-%m-%d %H:%M:%S')
    current_scheduled_info = redis_client.hgetall(redis_key)

    need_schedule = False

    if current_scheduled_info:
        current_scheduled_time_str = current_scheduled_info.get(b'time', b'').decode('utf-8')
        current_task_id = current_scheduled_info.get(b'task_id', b'').decode('utf-8')

        # Check if stored task is still pending
        task_alive = False
        if current_task_id:
            task_result = celery_app.AsyncResult(current_task_id)
            task_alive = task_result.state in SCHEDULED_TASK_ALIVE_STATES

        if not task_alive:
            log.info(
                f"Stored task {current_task_id} is no longer alive (state: {task_result.state if current_task_id else 'empty'}), rescheduling"
            )
            need_schedule = True
        else:
            current_scheduled_time = datetime.strptime(
                current_scheduled_time_str, '%Y-%m-%d %H:%M:%S'
            )
            current_scheduled_time_good = msk_today.replace(
                hour=current_scheduled_time.hour, minute=current_scheduled_time.minute,
                second=0, microsecond=0,
            )
            if abs(current_scheduled_time_good - event_time) > timedelta(minutes=4):
                log.info(f"Time changed from {current_scheduled_time_str} to {event_time_str}, rescheduling")
                need_schedule = True
            else:
                log.info(f"Task {current_task_id} still alive for {event_time_str}, skipping")
    else:
        need_schedule = True

    if need_schedule:
        # Revoke old task if exists
        if current_scheduled_info:
            current_task_id = current_scheduled_info.get(b'task_id', b'').decode('utf-8')
            if current_task_id:
                celery_app.control.revoke(current_task_id, terminate=False)

        result = post_to_telegram.apply_async((), eta=event_time)
        redis_client.hset(redis_key,
                          mapping={'time': event_time_str, 'task_id': result.id})
        log.info(f"Posting task scheduled to {event_time_str} (task_id: {result.id})")


GENERATED_POST_SCHEDULE_WINDOW = timedelta(hours=1)

THEME_ATTEMPTS_PER_SLOT = 15


@celery_app.task
def schedule_generated_posting_tasks():
    """Schedule per-platform generated post tasks based on PostingSchedule table."""
    log.info("Scheduling generated posting tasks based on PostingSchedule entries")
    time_posting_by_platform = Posting(log).get_next_time_posting()

    now_utc = datetime.now(timezone.utc)
    for platform, schedule in time_posting_by_platform.items():
        wait = schedule['eta_utc'] - now_utc
        if wait > GENERATED_POST_SCHEDULE_WINDOW:
            log.info(
                f"Next generated post ({platform}) at {schedule['eta_utc']}, "
                f"in {wait}, too far ahead — leaving it in the DB for now"
            )
            continue

        redis_key = city_module.migrate_legacy_key(
            redis_client, f'cg_posting_event:{platform}'
        )
        current_scheduled_info = redis_client.hgetall(redis_key)
        need_schedule = False

        if current_scheduled_info:
            current_scheduled_time_str = current_scheduled_info.get(b'time', b'').decode('utf-8')
            current_task_id = current_scheduled_info.get(b'task_id', b'').decode('utf-8')

            task_alive = False
            if current_task_id:
                task_result = celery_app.AsyncResult(current_task_id)
                task_alive = task_result.state in SCHEDULED_TASK_ALIVE_STATES

            if not task_alive:
                log.info(f"Stored task {current_task_id} ({platform}) is no longer alive, rescheduling")
                need_schedule = True
            else:
                current_scheduled_time = datetime.strptime(current_scheduled_time_str, '%Y-%m-%d %H:%M:%S')
                current_scheduled_time = pytz.UTC.localize(current_scheduled_time)
                current_schedule_id = current_scheduled_info.get(b'schedule_id', b'').decode('utf-8')
                if abs(current_scheduled_time - schedule['eta_utc']) > timedelta(minutes=5):
                    log.info(f"Time changed for {platform}, rescheduling")
                    need_schedule = True
                elif current_schedule_id != str(schedule['schedule_id']):
                    # Swapped slots: the queued task would find its own row moved and skip.
                    log.info(
                        f"Slot {platform} now holds schedule {schedule['schedule_id']} "
                        f"(queued: {current_schedule_id}), rescheduling"
                    )
                    need_schedule = True
                else:
                    log.info(f"Task {current_task_id} ({platform}) still alive, skipping")
        else:
            need_schedule = True

        if need_schedule:
            if current_scheduled_info:
                current_task_id = current_scheduled_info.get(b'task_id', b'').decode('utf-8')
                if current_task_id:
                    celery_app.control.revoke(current_task_id, terminate=False)

            schedule_id = schedule['schedule_id']
            result = post_generated_by_schedule.apply_async((schedule_id,), eta=schedule['eta_utc'])
            schedule_time_str = schedule['eta_utc'].strftime('%Y-%m-%d %H:%M:%S')
            redis_client.hset(redis_key,
                              mapping={'time': schedule_time_str, 'task_id': result.id, 'schedule_id': str(schedule_id)})
            log.info(f"Generated posting task ({platform}) scheduled to {schedule_time_str}")


@celery_app.task
def work_with_expired_events():
    log.info("Start working with expired events.")
    msk_today = get_msk_today()
    expired_stats = crud.update_expired_events(msk_today + timedelta(hours=1))
    log.info(
        f"Expired ReadyToPost: to_api={expired_stats.get('to_api', 0)} "
        f"(is_ready=True → OnlyApi), expired={expired_stats.get('expired', 0)} (is_ready=False/NULL)"
    )
    crud.remove_event_from_dsn_bot(msk_today + timedelta(hours=1))
    crud.remove_old_not_approved_events(msk_today + timedelta(hours=1))
    log.info("Finished with expired events.")


@celery_app.task(soft_time_limit=1800, time_limit=1920)
def update_events():
    log.info("Start updating events.")

    msk_today = get_msk_today()
    log.info("Remove old events")
    work_with_expired_events.apply_async()

    log.info("Getting events from approved organizations for next 7 days")
    approved_events = events.from_approved_organizations(days=7)
    log.info(f"Collected {len(approved_events)} approved events.")

    _update_events(
        approved_events,
        table="events_events2post",
        msk_today=msk_today
    )

    for name, days in events.not_approved_rotation(days=7):
        log.info(f"Getting new events from {name} for next {days} days")
        try:
            other_events = _scrape_for_ingestion(name, days)
            log.info(f"Collected {len(other_events)} events from {name}")
            _update_events(
                other_events, table="events_eventsnotapprovednew", msk_today=msk_today
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            log.exception(f"Scraper '{name}' failed, continuing with the next one")

    events_count = len(crud.get_events_from_all_tables())

    log.info(f"Events count in database: {events_count}")


def _scrape_for_ingestion(name, days):
    if name != "cfg":
        return events.run_scraper(name, days)

    extractor = UrlEventExtractor(fetch=lambda url: fetch_page(url, timeout=4))

    def enrich(event):
        try:
            return extractor.enrich_cfg_event(event)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            log.exception("CFG enrichment failed for %s", event.event_id)
            return event

    return events.run_scraper(name, days, transform=enrich)


def _update_events(events, table, msk_today):
    log.info("Checking for existing events")
    new_events = dsn_site.get_new_events(events)
    log.info(f"New events count = {len(new_events)}")

    if len(new_events) > 0:
        log.info("Updating database")
        inserted_ids = []

        if table == "events_events2post":
            inserted_ids = crud.add_events_to_post(new_events, explored_date=msk_today)
            log.info("Fill empty post time")
            answer = dsn_site_session.fill_empty_post_time()
        else:
            inserted_ids = crud.add_events(new_events, explored_date=msk_today, table=table)

        return inserted_ids


@celery_app.task(soft_time_limit=1800, time_limit=1920)
def update_event_from_sites(sites=None, days=7):
    if sites is None or sites[0] == 'all':
        sites = ['timepad', 'ticketscloud', 'radario', 'vk', 'qtickets', 'mts', 'culture', 'kassir', 'afisha', 'yandex']
    log.info("Start updating events from special sites.")
    msk_today = get_msk_today()

    for site in sites:
        if site not in events.escraper_sites:
            continue
        if not events._is_scraper_enabled(site):
            log.info(f"Scraper '{site}' is disabled in settings, skipping.")
            continue
        log.info(f"Getting new events from {site} for next {days} days")
        other_events = _scrape_for_ingestion(site, days)
        log.info(f"Collected {len(other_events)} events")

        _update_events(other_events, table="events_eventsnotapprovednew", msk_today=msk_today)

    events_count = len(crud.get_events_from_all_tables())

    log.info(f"Events count in database: {events_count}")


@celery_app.task
def move_approved():
    log.info("Move approved events")
    moved_ids = crud.move_approved_to_posts()
    log.info(f"Moved {len(moved_ids)} approved events to Events2Posts: {moved_ids}")


@celery_app.task
def is_empty_check():
    log.info("Check for available events in table 3")

    not_published_count = dsn_site.not_published_count()
    text = None

    if not_published_count == 1:
        text = "Warning: posting last event."

    elif not_published_count == 0:
        text = "Warning: not found events for posting."

    if text:
        dev_channel.send_text(text)


@celery_app.task
def events_from_url(event_url=None):
    log.info("Start get post from url.")
    msk_today = get_msk_today()
    events_from_urls = []
    events_to_parse = crud.get_scrape_it_events()
    list_event_to_parse = [event.url for event in events_to_parse]

    if event_url is not None:
        list_event_to_parse.append(event_url)

    not_existed_parser_event = []

    for url in list_event_to_parse:
        event = events.from_url(url)
        if event is not None:
            events_from_urls.append(event)
        else:
            not_existed_parser_event.append(url)

    if not_existed_parser_event:
        download_event_page.apply_async([not_existed_parser_event])

    if not events_from_urls:
        log.info("Nothing from url")
        return

    list_event_id = [event.event_id for event in events_to_parse]
    if list_event_id:
        crud.delete_events2post_by_event_id(list_event_id)

    crud.add_events_to_post(events_from_urls, explored_date=msk_today)


@celery_app.task
def download_event_page(urls=[]):
    """Admin 'Scrape' links no parser knows: extract and add straight to the queue."""
    for url in urls:
        result = event_from_any_url(url, trusted=True)
        if result.get("created_ids") or result.get("existing"):
            crud.delete_scrape_rows([url])


@celery_app.task(
    bind=True,
    autoretry_for=(OpenAIError, AnthropicAPIStatusError),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=600,
    rate_limit='2/m',
)
def ai_update_event(self, event={}, is_new=0, task=None, verify_source=False):
    log.info("Start get post from url.")

    msk_today = get_msk_today()
    ai_helper = AIHelper(task=task)

    proof = None
    if task == 'channel' or verify_source:
        excerpt, proof = editorial_source_context(event.get('url') or '', event)
        event = {**event, 'source_page_excerpt': excerpt}
        if proof:
            event.update(from_date=proof['start'], to_date=proof['end'])
            event['source_page_excerpt'] = (
                f"schema.org/Event: startDate={proof['start']}, endDate={proof['end']}\n{excerpt}"
            )
    ai_event = ai_helper.new_event_data(event)
    if proof and ai_event.get('prepared_text'):
        bd = ai_event.get('score_breakdown') or {}
        check = bd.get('fact_check') or {}
        if check.get('status') == 'ok':
            ai_event['_verified_session_end'] = proof
        elif check.get('status') != 'conflict':
            # The proposed time entered the prompt. Never publish its prose on an inconclusive check.
            ai_event['score_breakdown'] = {**bd, 'fact_check': {
                'status': 'conflict', 'reason': 'Session end differs; source review was inconclusive.',
                'review_version': 2,
            }}
    if is_new == 1:
        ai_event['event_id'] = 'AI-' + str(datetime.today().timestamp())[0:10]
        new_event_tuple = events.Event.from_dict(ai_event)
        crud.add_events_to_post([new_event_tuple], explored_date=msk_today)
    return ai_event


@celery_app.task
def ai_moderate_events(events_for_moderation=[], example_of_good_events=[]):
    log.info(f"Start AI moderation process for {len(events_for_moderation)} events.")

    moderator = EventModerator()
    if not example_of_good_events:
        params = {
            'fields': ['title', 'url', 'price', 'address', 'place_id', 'prepared_text', 'category'],
            'limit': 10, 'page': 1
        }
        parameters = EventRequestParameters(**params).with_defaults()
        example_of_good_events = crud.get_events_by_date_and_category(parameters)

    from .helper.telegram_candidates import review_ids_from_input

    approved_ids = moderator.moderate_events(events_for_moderation, example_of_good_events)

    return review_ids_from_input(approved_ids, events_for_moderation)


@celery_app.task
def ai_moderate_not_approved_events(parameters: dict):
    params = EventRequestParameters(**parameters)
    not_approved_events = crud.get_not_approved_events(params)
    if not not_approved_events:
        return {"message": "No events to moderate."}

    task = chain(
        ai_moderate_events.s(not_approved_events, []),
        update_approved_events.s()
    ).apply_async()

    return {"message": "AI moderation started.", "task_id": task.id}


@celery_app.task
def update_approved_events(event_ids):
    if event_ids:
        crud.update_not_approved_events_set_approved(event_ids)
        return {"message": f"Approved {len(event_ids)} events.", "event_ids": event_ids}
    return {"message": "No events were approved."}


@celery_app.task
def full_update():
    update_parameters.apply_async()
    is_empty_check.apply_async()
    move_approved.apply_async()
    events_from_url.apply_async()
    update_events.apply_async()

    dev_channel.send_file(LOG_FILE, mode="r+b", with_remove=True)

    next_time = dsn_site.next_task_time(
        msk_today=get_msk_today(replace_seconds=True)
    )

    msg = "Next scheduled time in {time}".format(
        time=next_time.strftime(STRFTIME),
    )
    try:
        dev_channel.send_text(msg)
    except Exception as e:
        log.warning(f"Failed to send dev message: {e}")


@celery_app.task(
    bind=True,
    autoretry_for=(requests.RequestException, ValueError),
    max_retries=3, retry_backoff=30, retry_backoff_max=300,
)
def update_parameters(self, parameters={}):
    """Refresh AI prompts and other DSN parameters from Django into Redis.



    Parsing, TTL and the Redis write live in
    ``dsn_parameters.fetch_and_store_parameters`` so the reactive synchronous
    refresh in ``DSNParameters.read_param`` shares exactly the same logic.
    """
    fetch_and_store_parameters(parameters)


@celery_app.task
def prepare_events(parameters: dict):
    params = EventRequestParameters(**parameters)
    events = crud.get_approved_events(params)

    if not events:
        return {"message": "No events to remake posts."}

    update_tasks = chord(
        (
            chain(
                ai_update_event.s(event, verify_source=has_source_conflict(event.get('score_breakdown'))),
                update_event.s(event['id']),
            )
            for event in events
        ),
        remake_events.s(),
    )

    task_group = update_tasks.apply_async()
    return {"message": "AI update started.", "task_id": task_group.id}


@celery_app.task
def prepare_unprepared_events(limit: int = 15):
    """Beat task: prepare events where is_ready IS NULL (draft, not yet processed by AI).

    Most of the existing limit goes to high editorial priority, with a small
    reservation for imminent and oldest cards (see ``crud.get_unprepared_events``).
    """
    backfill = (
        crud.get_channel_editorial_backfill(limit=min(2, limit // 3))
        if limit >= 3 else []
    )
    events = backfill + crud.get_unprepared_events(limit=limit - len(backfill))

    if not events:
        log.info("No unprepared events found.")
        return {"message": "No unprepared events.", "count": 0}

    log.info(
        f"Preparing {len(events)} unprepared events "
        f"(ids={[e.get('id') for e in events]})."
    )

    update_tasks = chord(
        (
            chain(ai_update_event.s(event, task='channel'), update_event.s(event['id']))
            for event in events
        ),
        remake_events.s(),
    )

    task_group = update_tasks.apply_async()
    return {
        "message": f"AI prepare started for {len(events)} events.",
        "task_id": task_group.id,
    }


@celery_app.task
def prepare_api_events(limit: int = None):
    """Beat task: AI-prepare `OnlyApi` events so digests don't quote raw source text.`
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    if limit is None:
        limit = settings.features.get("prepare_api_events_limit", 0)
    limit = int(limit or 0)
    if limit <= 0:
        log.info("prepare_api_events: disabled (prepare_api_events_limit=0)")
        return {"message": "disabled", "count": 0}

    channel_backlog = crud.count_unprepared_events(statuses=("ReadyToPost",))
    channel_limit = int(settings.prepare_events_limit or 0)
    if channel_limit and channel_backlog >= channel_limit:
        log.info(
            f"prepare_api_events: skipped, channel backlog {channel_backlog} "
            f">= prepare_events_limit {channel_limit}"
        )
        return {
            "message": "skipped: channel queue has priority",
            "count": 0,
            "channel_backlog": channel_backlog,
        }

    events = crud.get_unprepared_events(
        limit=limit, statuses=("OnlyApi",), queue_head=0
    )
    if not events:
        log.info("No unprepared OnlyApi events found.")
        return {"message": "No unprepared OnlyApi events.", "count": 0}

    log.info(
        f"Preparing {len(events)} OnlyApi events "
        f"(ids={[e.get('id') for e in events]})."
    )
    task_group = chord(
        (
            chain(ai_update_event.s(event, task='api'), update_event.s(event['id']))
            for event in events
        ),
        remake_events.s(),
    ).apply_async()
    return {
        "message": f"AI prepare started for {len(events)} OnlyApi events.",
        "task_id": task_group.id,
    }


@celery_app.task
def embed_single_event(event_id: int, table: str = "events2posts"):
    """On-demand embedding for one event (e.g. dispatched by the /similar API on a miss).

    Returns {'status': 'embedded'|'no_text'|'not_found', 'event_id': id, 'model': label}.
    Errors propagate so the Celery task ends up FAILURE and clients see it via /tasks/status.
    """
    from .database.database_orm import get_db_session
    from .database.models import Events2Posts, EventsNotApproved

    model_cls = {"events2posts": Events2Posts, "not_approved": EventsNotApproved}.get(
        table
    )
    if model_cls is None:
        raise ValueError(f"Unknown table {table!r}")

    with get_db_session() as db:
        row = db.query(model_cls).filter(model_cls.id == event_id).first()
        if row is None:
            return {"status": "not_found", "event_id": event_id}

        text = build_embedding_input(row)
        if not text:
            return {"status": "no_text", "event_id": event_id}

        client = EmbeddingClient()
        vector = client.embed_batch([text])[0]
        row.embedding = vector
        row.embedding_model = client.model_label
        row.embedding_updated_at = datetime.now()
        db.commit()

        return {"status": "embedded", "event_id": event_id, "model": client.model_label}


@celery_app.task
def embed_unembedded_events(
    limit: int = 100,
    table: str = "both",
    provider: str = None,
    min_score: int = None,
    only_future: bool = False,
    event_ids: list[int] | None = None,
):
    """Backfill / refresh embeddings for Events2Posts and EventsNotApproved.

    Picks rows where embedding IS NULL OR embedding_model != current model_label.
    Changing provider/model regenerates on the next run automatically.
    table ∈ {"both", "events2posts", "not_approved"}.
    provider: None → uses EMBEDDING_PROVIDER env var (default "gemini"), or pass "openai".
    min_score / only_future: optional filters used by auto_promote_by_score to
    embed exactly the promotion candidates before the dedup gate runs.
    event_ids additionally scopes a targeted promotion batch to its own rows.
    """
    from sqlalchemy import or_
    from sqlalchemy.orm import joinedload

    from .database.database_orm import get_db_session
    from .database.models import Events2Posts, EventsNotApproved

    tables_map = {
        "events2posts": [Events2Posts],
        "not_approved": [EventsNotApproved],
        "both": [Events2Posts, EventsNotApproved],
    }
    if table not in tables_map:
        raise ValueError(f"Unknown table {table!r}, expected one of {list(tables_map)}")

    client = EmbeddingClient(provider=provider)
    model_label = client.model_label
    total = 0

    for model_cls in tables_map[table]:
        with get_db_session() as db:
            query = (
                db.query(model_cls)
                .options(joinedload(model_cls.place))
                .filter(
                    or_(
                        model_cls.embedding.is_(None),
                        model_cls.embedding_model != model_label,
                    )
                )
            )
            if event_ids is not None:
                query = query.filter(model_cls.id.in_(event_ids))
            if min_score is not None:
                query = query.filter(model_cls.score >= min_score)
            if only_future:
                msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
                query = query.filter(model_cls.from_date > msk_now)
            rows = query.order_by(model_cls.id.desc()).limit(limit).all()
            if not rows:
                continue

            texts = [build_embedding_input(r) for r in rows]
            # Empty input would 400 from the API. Skip those rows for this run.
            valid = [(r, t) for r, t in zip(rows, texts) if t]
            if not valid:
                log.info(
                    f"{model_cls.__tablename__}: {len(rows)} rows have empty embedding input, skipping."
                )
                continue

            vectors = client.embed_batch([t for _, t in valid])
            now = datetime.now()
            for (row, _), vector in zip(valid, vectors):
                row.embedding = vector
                row.embedding_model = model_label
                row.embedding_updated_at = now
            db.commit()
            total += len(valid)
            log.info(f"{model_cls.__tablename__}: embedded {len(valid)} rows.")

    log.info(f"embed_unembedded_events done: {total} rows (table={table}).")
    return {"embedded": total, "table": table}


@celery_app.task
def dedupe_channel_queue(dry_run: bool = False):
    """Sweep the ReadyToPost queue for embedding near-duplicates.

    Safety net behind the promote-time gate: catches duplicates from every
    inflow (approved orgs, manual adds, promote runs that predate embeddings).
    Scheduled after embed_unembedded_events so fresh rows have vectors.
    Thresholds come from settings.scoring (embedding_dedup_*).
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    scoring_cfg = getattr(settings, "scoring", {}) or {}
    result = crud.dedupe_ready_queue(
        max_distance=scoring_cfg.get("embedding_dedup_max_distance", 0.08),
        lookup_days=scoring_cfg.get("embedding_dedup_lookup_days", 180),
        dry_run=dry_run,
    )
    log.info(
        f"dedupe_channel_queue: checked {result['checked']} ReadyToPost, "
        f"demoted {len(result['decisions'])} (dry_run={dry_run}): {result['decisions']}"
    )
    return result


_WEEKDAYS_RU = [
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
]


_DEFAULT_SEMANTIC_MAX_DISTANCE = 1.0


def _relaxation_notes(base, winner):
    """Human-readable (RU) diff of how ``winner`` filters loosened ``base``.

    Returns an empty list when nothing was relaxed (the strict search hit).
    """
    notes = []
    price_relaxed = (base["free_only"] and not winner["free_only"]) or (
        base["price_max"] is not None and winner["price_max"] is None
    )
    if price_relaxed:
        notes.append("без ограничения по цене")
    if (base["date_from"] or base["date_to"]) and not (
        winner["date_from"] or winner["date_to"]
    ):
        notes.append("по ближайшим датам")
    elif base["date_to"] and winner["date_to"] and winner["date_to"] > base["date_to"]:
        notes.append("с расширенными датами")
    if base["category_ids"] and not winner["category_ids"]:
        notes.append("по всем категориям")
    return notes


@celery_app.task(
    bind=True,
    autoretry_for=(OpenAIError,),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=600,
    rate_limit='2/m',
)
def semantic_event_search(self, message, limit=5, max_distance=None, history=None):
    """Natural-language event search: LLM intent → embedding → filtered vector search.

    1. QueryAnalyzer (OpenAI gpt-4o-mini by default) turns the free-text message
       into a semantic query plus hard filters (dates/categories/price). Relative
       dates are resolved deterministically in Python against today's MSK date.
    2. EmbeddingClient embeds the semantic query (same provider events use).
    3. crud.search_events_by_embedding ranks publicly-valid events by cosine
       distance with those filters applied.
    4. A second cheap LLM call writes a warm ``reply`` grounded in the results
       (chit-chat turns get their reply inline from step 1 instead).

    rate_limit/retry mirror ai_update_event because embeddings still run on
    Gemini's tight free tier. Result is JSON-safe (crud returns ISO date
    strings) for the Redis backend.
    """
    msk_now = get_msk_today()
    today = msk_now.date()

    analyzer = QueryAnalyzer(DSNParameters())
    analysis = analyzer.analyze(
        message,
        today=today,
        weekday_ru=_WEEKDAYS_RU[today.weekday()],
        history=history,
    )

    query_info = {
        "message": message,
        "semantic_query": analysis["semantic_query"],
        "date_human": format_date_range_ru(analysis["date_from"], analysis["date_to"]),
        "location": analysis["location"],
        "location_scope": analysis["location_scope"],
        "filters": {
            "category_ids": analysis["category_ids"],
            "date_from": (
                analysis["date_from"].isoformat() if analysis["date_from"] else None
            ),
            "date_to": analysis["date_to"].isoformat() if analysis["date_to"] else None,
            "price_max": analysis["price_max"],
            "free_only": analysis["free_only"],
            "keywords": analysis["keywords"],
            "location": analysis["location"],
        },
    }

    if not analysis["is_event_search"]:
        log.info(f"semantic_event_search: not an event search ({message!r})")
        # Chit-chat reply came inline from the analyzer — no extra LLM call.
        return {
            "status": "not_event_search",
            "query": query_info,
            "reply": analysis.get("reply"),
            "result": {"events": [], "total_count": 0, "request": {}},
        }

    # Guard direct callers that omit max_distance; the bot already sends ~1.0.
    if max_distance is None:
        max_distance = _DEFAULT_SEMANTIC_MAX_DISTANCE

    vector = EmbeddingClient().embed_batch([analysis["semantic_query"]])[0]
    model_label = current_embedding_model_label()

    from davai_s_nami_bot.settings.settings_loader import settings

    location = analysis["location"]
    location_ladder = (
        crud.resolve_location_ladder(
            location,
            scope=analysis["location_scope"],
            adjacency=getattr(settings, "metro_adjacency", {}),
        )
        if location
        else []
    )
    base_place_ids = location_ladder[0]["place_ids"] if location_ladder else None

    # The date range is made inclusive of whole days: from_date at 00:00, to_date
    # at end of day, in MSK (UTC+3). The DB columns are tz-aware UTC.
    msk_tz = timezone(timedelta(hours=3))

    def _run(filters):
        date_from = (
            datetime.combine(filters["date_from"], datetime.min.time(), tzinfo=msk_tz)
            if filters["date_from"]
            else None
        )
        date_to = (
            datetime.combine(filters["date_to"], datetime.max.time(), tzinfo=msk_tz)
            if filters["date_to"]
            else None
        )
        return crud.search_events_by_embedding(
            vector,
            model_label,
            date_from=date_from,
            date_to=date_to,
            category_ids=filters["category_ids"],
            price_max=filters["price_max"],
            free_only=filters["free_only"],
            limit=limit,
            max_distance=max_distance,
            keywords=analysis["keywords"],
            place_ids=filters["place_ids"],
            location_text=filters["location_text"],
        )

    base = {
        "category_ids": analysis["category_ids"],
        "price_max": analysis["price_max"],
        "free_only": analysis["free_only"],
        "date_from": analysis["date_from"],
        "date_to": analysis["date_to"],
        "place_ids": base_place_ids,
        "location_text": location,
        "loc_note": None,
    }
    attempts = [dict(base)]
    cur = dict(base)
    if cur["free_only"] or cur["price_max"] is not None:
        cur = {**cur, "free_only": False, "price_max": None}
        attempts.append(dict(cur))
    if cur["date_from"] or cur["date_to"]:
        window_end = cur["date_to"] or cur["date_from"]
        cur = {**cur, "date_to": window_end + timedelta(days=14)}
        attempts.append(dict(cur))
        cur = {**cur, "date_from": None, "date_to": None}
        attempts.append(dict(cur))
    if cur["category_ids"]:
        cur = {**cur, "category_ids": []}
        attempts.append(dict(cur))
    if location:
        for rung in location_ladder[1:]:
            cur = {
                **cur,
                "place_ids": rung["place_ids"],
                "location_text": None,
                "loc_note": f"расширил до «{rung['widened_to']}»",
            }
            attempts.append(dict(cur))
        cur = {
            **cur,
            "place_ids": None,
            "location_text": None,
            "loc_note": "по всему городу",
        }
        attempts.append(dict(cur))

    result, winner = None, attempts[0]
    for winner in attempts:
        result = _run(winner)
        if result["total_count"] > 0:
            break

    relaxed_notes = _relaxation_notes(base, winner)
    if winner.get("loc_note"):
        relaxed_notes.append(winner["loc_note"])

    query_info["relaxed"] = relaxed_notes
    query_info["date_human"] = format_date_range_ru(
        winner["date_from"], winner["date_to"]
    )
    query_info["filters"].update(
        {
            "category_ids": winner["category_ids"],
            "price_max": winner["price_max"],
            "free_only": winner["free_only"],
            "date_from": (
                winner["date_from"].isoformat() if winner["date_from"] else None
            ),
            "date_to": winner["date_to"].isoformat() if winner["date_to"] else None,
            "location": winner["location_text"],
        }
    )

    log.info(
        f"semantic_event_search: {result['total_count']} events for {message!r}"
        + (f" (relaxed: {relaxed_notes})" if relaxed_notes else "")
    )

    # Warm intro grounded in the actual results (second, cheap mini-model call;
    # returns None on failure so the bot falls back to its own header).
    reply = analyzer.generate_reply(
        message=message,
        analysis=analysis,
        events=result["events"],
        relaxed_notes=relaxed_notes,
    )
    return {"status": "success", "query": query_info, "reply": reply, "result": result}


@celery_app.task
def auto_promote_by_score(
    min_score: int = 70,
    limit: int = 20,
    uncategorized_min_score: int = 80,
    social_min_score: int = 80,
):
    """Move high-scoring events from NotApproved to Events2Posts."""
    # Embed promotion candidates first so the embedding dedup gate inside
    # auto_promote_high_score_events has vectors to compare (the nightly
    # embed_unembedded_events run happens later, at 05:45).
    taste_pool_min = min_score - 10
    # route_mid_score_to_api selects on taste too — score its pool as well.
    from davai_s_nami_bot.settings.settings_loader import settings

    mid_cfg = settings.route_mid_score_to_api or {}
    if mid_cfg.get('enabled'):
        taste_pool_min = min(taste_pool_min, mid_cfg.get('min_score', 55))
    try:
        embed_unembedded_events(
            limit=150, table="not_approved", min_score=taste_pool_min, only_future=True
        )
    except Exception as e:
        log.warning(f"Pre-promote embedding failed, gate will be partial: {e}")

    # Fold the kNN taste component into candidate scores BEFORE the threshold
    # selection: similar-to-posted events get lifted, similar-to-spam demoted,
    # novel events (no close neighbours) keep their base score untouched.
    try:
        taste_stats = crud.apply_taste_to_promote_candidates(
            pool_min_score=taste_pool_min
        )
        log.info(f"Taste rescoring before promote: {taste_stats}")
    except Exception as e:
        log.warning(f"Taste rescoring failed, promoting on base scores: {e}")

    promoted_ids = crud.auto_promote_high_score_events(
        min_score=min_score,
        limit=limit,
        uncategorized_min_score=uncategorized_min_score,
        social_min_score=social_min_score,
    )
    log.info(f"Auto-promoted {len(promoted_ids)} events with score >= {min_score}")

    if promoted_ids:
        dsn_site_session.fill_empty_post_time()
        log.info("Filled empty post times for promoted events")

        upload_event_images_to_s3.apply_async(args=[promoted_ids])
        log.info(f"Scheduled S3 image upload for {len(promoted_ids)} events")

    return {"promoted_count": len(promoted_ids), "promoted_ids": promoted_ids}


@celery_app.task
def route_mid_score_to_api(dry_run: bool = False):
    """Move evidenced mid-score NotApproved events (55-69) into OnlyApi.

    Config: settings.route_mid_score_to_api, policy: helper.mid_score_filter.
    dry_run=True returns the selection without writing.
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    cfg = settings.route_mid_score_to_api or {}
    result = crud.route_mid_score_to_api(cfg=cfg, dry_run=dry_run)
    log.info(
        f"Mid-score → OnlyApi: promoted={len(result['promoted_ids'])} "
        f"selected={len(result['selected'])} dry_run={dry_run}"
    )
    if result['promoted_ids']:
        upload_event_images_to_s3.apply_async(args=[result['promoted_ids']])
    return result


@celery_app.task
def auto_route_to_api():
    """Move low-priority ReadyToPost events off the channel into the OnlyApi status.

    Parameters are read from settings.auto_route_to_api. If the section is empty
    or enabled=False the task is not scheduled in beat; a manual call still
    runs with crud.route_events_to_api defaults.
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    cfg = settings.auto_route_to_api or {}
    routed_ids = crud.route_events_to_api(
        min_score=cfg.get('min_score', 55),
        hard_min_score=cfg.get('hard_min_score', 35),
        low_category_ids=cfg.get('low_category_ids') or [],
        far_days=cfg.get('far_days', 21),
        far_min_score=cfg.get('far_min_score', 75),
        limit=cfg.get('limit', 100),
        min_channel_queue=cfg.get('min_channel_queue', 20),
    )
    log.info(f"Auto-routed {len(routed_ids)} events to OnlyApi (cfg={cfg})")
    return {"routed_count": len(routed_ids), "routed_ids": routed_ids}


@celery_app.task
def route_unschedulable_events(dry_run=False):
    """Plan channel slots and both directions of automatic routing."""
    if crud.get_posting_slots('event') == []:
        return {'routed_count': 0, 'routed_ids': [], 'assignments': [],
                'changes': [], 'warnings': [], 'skipped': 'no_event_slots'}
    result = crud.route_unschedulable_events(dry_run=dry_run)
    if isinstance(result, list):  # Compatibility with older worker adapters.
        result = {'routed_count': len(result), 'routed_ids': result}
    log.info(f"Channel schedule: {result}")
    return result


@celery_app.task
def distribute_event_queue(protect_first=None):
    """Compatibility task: never reorder dates independently of the planner."""
    result = crud.schedule_channel_events(dry_run=False, reselect=False)
    return {**result, 'reordered_count': len(result.get('assignments', []))}


@celery_app.task
def auto_moderate_mid_score_events(
    min_score: int = 40, max_score: int = 69, sample_size: int = 10
):
    """Auto-reject score < min_score, then AI-moderate a random mid-score sample.

    sample_size=0 keeps only the auto-reject.
    """
    # Auto-reject junk (score < min_score)
    rejected_count = crud.auto_reject_low_score_events(max_score=min_score - 1)
    log.info(f"Auto-rejected {rejected_count} events with score < {min_score}")
    # Optional Telegram-only preview: never auto-approve these uncertain source records.
    # Keeps the existing moderator and task, with bounded suggestions in its result/log.
    tg_cfg = settings.escraper_parameters.get("tg") or {}
    try:
        preview_limit = max(0, min(10, int(tg_cfg.get("review_preview_limit", 0))))
    except (ValueError, TypeError):
        preview_limit = 0
    preview = {}
    if preview_limit:
        from .helper.telegram_candidates import review_ids_from_input

        candidates = crud.get_telegram_review_candidates(limit=preview_limit)
        try:
            suggestions = ai_moderate_events(candidates, []) if candidates else []
        except Exception:
            log.exception("Telegram review preview failed")
            suggestions = []
            preview["telegram_review_failed"] = True
        preview.update({
            "telegram_reviewed_ids": [row["id"] for row in candidates],
            "telegram_suggested_ids": review_ids_from_input(suggestions, candidates),
        })
        log.info("Telegram review preview (no approval): %s", preview)
    if sample_size <= 0:
        return {"rejected_count": rejected_count, "moderated_count": 0,
                "approved_ids": [], **preview}

    # Preserve generic moderation, but don't auto-approve Telegram in preview mode.
    events = crud.get_mid_score_events_sample(
        min_score=min_score, max_score=max_score, sample_size=sample_size,
        **({"exclude_telegram": True} if preview_limit else {}),
    )
    if not events:
        log.info("No mid-score events for AI moderation")
        return {
            "rejected_count": rejected_count,
            "moderated_count": 0,
            "approved_ids": [],
            **preview,
        }

    log.info(f"Sending {len(events)} mid-score events for AI moderation")
    task = chain(
        ai_moderate_events.s(events, []),
        update_approved_events.s()
    ).apply_async()

    return {
        "rejected_count": rejected_count,
        "moderated_count": len(events),
        "task_id": task.id,
        **preview,
    }


@celery_app.task
def update_event(new_event_data, event_id):
    if new_event_data is None:
        return {"message": f"Skipping event {event_id}, no update data"}

    verified_end = new_event_data.pop('_verified_session_end', None)
    has_price_int = 'price_int' in new_event_data
    price_int = new_event_data.get('price_int')
    new_event_data = {k: v for k, v in new_event_data.items() if v is not None}
    if has_source_conflict(new_event_data.get('score_breakdown')):
        metadata = {'score_breakdown': new_event_data['score_breakdown']}
        if crud.update_approved_event(event_id, metadata):
            log.info("Event %s held for source conflict", event_id)
            return {"message": "source_conflict", "event_id": event_id}
        return {"message": "conflict_write_skipped"}
    if has_price_int and (type(price_int) is not int or not 0 <= price_int < 2**31):
        new_event_data['price_int'] = -1

    # AI relevance check — reject irrelevant events before posting
    ai_relevant = new_event_data.pop('ai_relevant', True)
    ai_reject_reason = new_event_data.pop('ai_reject_reason', None)
    if ai_relevant is False or str(ai_relevant).strip().lower() in ('нет', 'no', 'false'):
        log.info(f"Event {event_id} rejected by AI: {ai_reject_reason}")
        if crud.reject_event_by_ai(event_id, reason=ai_reject_reason):
            return {"message": f"Event {event_id} rejected by AI", "reason": ai_reject_reason}

    if new_event_data.get('prepared_text'):
        new_event_data['is_ready'] = True
        proof_args = {'verified_end': verified_end} if verified_end else {}
        if crud.update_approved_event(event_id, new_event_data, **proof_args):
            crud.remake_event_post(
                event_id,
                save=True,
                prefer_category_str=bool(new_event_data.get('category')),
                preserve_price_int=has_price_int,
            )
            score_data = crud.recalculate_event_score(event_id) or {}
            if 'score_breakdown' in score_data:
                from .scoring import parse_breakdown
                score_data['score_breakdown'] = parse_breakdown(score_data['score_breakdown']) or {}
            return {**new_event_data, **score_data, "event_id": event_id}

    return {"message": f"Skipping event {event_id}, no update data"}


@celery_app.task
def remake_events(events):
    # Post regeneration now happens locally inside update_event via
    # crud.remake_event_post; this chord callback only collects the ids.
    event_ids = [
        event.get('id') or event.get('event_id')
        for event in events
        if event.get('id') or event.get('event_id')
    ]
    return {"remade_ids": event_ids, "count": len(event_ids)}


@celery_app.task
def get_posted_events(parameters: dict):
    params = EventRequestParameters(**parameters).with_defaults()

    events = crud.get_events_by_date_and_category(params)
    result = {'request': parameters, 'events': events}
    return result


@celery_app.task
def get_places(parameters: dict):
    params = PlaceRequestParameters(**parameters)

    places = crud.get_places(params)
    result = {
        'request': parameters,
        'places': places
    }
    return result


@celery_app.task
def get_exhibitions_celery(parameters={}):
    exhibs = crud.get_exhibitions()

    return exhibs


@celery_app.task
def log_api_request(request_info: dict):
    """
    Log API request information to the database.
    
    Parameters
    ----------
    request_info : dict
        Dictionary containing information about the API request:
        - ip: str - IP address of the requester
        - endpoint: str - API endpoint that was accessed
        - method: str - HTTP method used (GET, POST, etc.)
        - status_code: int - HTTP status code of the response
        - timestamp: str - Time when the request was made
        - user_agent: str - User agent of the requester (optional)
        - request_data: dict - Request data/parameters (optional)
    """
    log.info(f"Logging API request from {request_info.get('ip')} to {request_info.get('endpoint')}")
    
    try:
        # Save request info to database using CRUD operations
        crud.save_api_request_log(request_info)
        log.info("API request log saved successfully")
    except Exception as e:
        log.error(f"Error saving API request log: {e}")


@celery_app.task
def send_message_to_telegram(message: str, chat_id: int):
    """
    Send a message to a specific Telegram chat.

    Parameters
    ----------
    message : str
        The message to be sent.
    chat_id : int
        The ID of the Telegram chat where the message will be sent.
    """
    try:
        clients.Telegram().send_text(text=message, destination_id=chat_id)
        log.info(f"Message sent to chat {chat_id}: {message}")
    except Exception as e:
        log.error(f"Failed to send message to chat {chat_id}: {e}")


def reminder_text(reminder):
    """MarkdownV2 reminder for a saved event: title (linked to the channel post
    when there is one) and the start in MSK. The Telegram client sends with
    parse_mode=MarkdownV2, so every piece is escaped here."""
    title = escape_v2(reminder.get('title') or 'мероприятие')
    url = reminder.get('post_url') or ''
    name = f"[{title}]({escape_v2_url(url)})" if url.startswith('http') else title
    text = f"⏰ Напоминаю: скоро {name}"
    start = reminder.get('from_date')
    if start:
        # from_date is stored in UTC; a naive value is UTC as well.
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        local = start.astimezone(theme_post.MSK_TZ)
        text += escape_v2(f"\nНачало — {themes._plain_date(local)} в {local:%H:%M}.")
    return text


@celery_app.task
def process_reminders():
    reminders = crud.get_pending_reminders()
    for reminder in reminders:
        if not reminder['telegram_id']:
            continue
        try:
            send_message_to_telegram.delay(reminder_text(reminder), reminder['telegram_id'])
            crud.mark_reminder_sent(reminder['id'])
        except Exception as e:
            log.error(f"Failed to send reminder {reminder['id']}: {e}")


@celery_app.task
def content_generator_event_selection(filter_set_id: int):
    generator_post = GeneratorPost()
    event_selection = generator_post.event_selection(filter_set_id)
    return event_selection


@celery_app.task
def content_generator_generate_post(
    event_selection_id: int, post_template_id: int, generated_by_id: int = None
):
    # Order matches the API router and generate_post_by_template.
    generator_post = GeneratorPost()
    post = generator_post.generate_post_by_template(
        event_selection_id=event_selection_id,
        post_template_id=post_template_id,
        generated_by_id=generated_by_id,
    )
    return post


@celery_app.task
def content_generator_generate_post_ai(
    event_selection_id: int = None,
    event_ids: list = None,
    post_template_id: int = None,
    title: str = None,
):
    generator_post = GeneratorPost()
    post = generator_post.generate_post_by_ai(
        event_selection_id=event_selection_id,
        event_ids=event_ids,
        post_template_id=post_template_id,
        title=title,
    )
    return post


@celery_app.task
def content_generator_theme_post(filter_set_id: int = None, dry_run: bool = False):
    """Build one themed digest post (semantic selection → AI comments → render).

    Without ``filter_set_id`` the least-recently-posted active theme is used, so
    the beat entry rotates through themes on its own. ``dry_run=True`` returns
    the rendered post without writing anything — for previewing a new theme.
    """
    result = theme_post.build_theme_post(filter_set_id=filter_set_id, dry_run=dry_run)
    log.info(
        f"Theme post: status={result.get('status')} theme={result.get('theme')!r} "
        f"len={result.get('length')} (raw {result.get('raw_length')}) "
        f"shown={len(result.get('shown_ids') or [])} pool={result.get('pool_size')}"
    )
    return result


@celery_app.task(soft_time_limit=1800, time_limit=1920)
def schedule_theme_post(
    days_ahead: int = None, platform: str = 'telegram', publish_hour: int = None,
    publish_minute: int = None, filter_set_id: int = None,
):
    """Keep the next ``days_ahead`` publication slots filled with themed drafts.

    Runs daily and tops the plan back up rather than producing exactly one post:
    a two-day plan means a bad draft can be fixed or deleted in Django a day
    before it goes out, and one failed run doesn't leave a hole in the channel.

    Idempotent — a slot that already holds an unposted schedule is skipped, so
    re-running mid-day adds nothing. Each draft is built for **its own**
    publication date (dates, weekend-theme preference), and themes planned
    earlier in the same run are excluded from later slots so a two-day plan does
    not run the same theme twice.
    """
    from davai_s_nami_bot.settings.settings_loader import settings

    cfg = settings.content_generator or {}
    if days_ahead is None:
        days_ahead = 1 if filter_set_id else cfg.get('theme_post_days_ahead', 2)
    publish_hour = publish_hour if publish_hour is not None else cfg.get('theme_post_publish_hour', 20)
    publish_minute = (
        publish_minute if publish_minute is not None
        else cfg.get('theme_post_publish_minute', 30)
    )
    after_last = cfg.get('theme_post_publish_after_last_event', True)
    offset_hours = cfg.get('theme_post_publish_offset_hours', 2)
    latest = time(
        cfg.get('theme_post_publish_latest_hour', 22),
        cfg.get('theme_post_publish_latest_minute', 0),
    )
    fallback = time(publish_hour, publish_minute)

    def resolve_time(day):
        """Publication time for `day`, after that day's last individual event post."""
        last_event_at = None
        if after_last:
            day_start = datetime.combine(day, time.min, tzinfo=theme_post.MSK_TZ)
            last_event_at = crud.get_last_event_post_time(
                day_start, day_start + timedelta(days=1) - timedelta(seconds=1)
            )
        return theme_post.slot_after_last_event(
            day, last_event_at, offset_hours, fallback, latest, theme_post.MSK_TZ
        )

    now = datetime.now(theme_post.MSK_TZ)
    digest_slots = crud.get_posting_slots('digest')
    by_slot = bool(digest_slots)
    if by_slot:
        slots = theme_post.digest_slot_plan(now, days_ahead, digest_slots)
    else:
        slots = theme_post.planning_slots(now, days_ahead, resolve_time)
    log.info(
        f"Theme post planner: {len(slots)} slot(s), "
        f"{'PostingTime digest slots' if by_slot else 'after-last-event fallback'}"
    )
    if not slots:
        log.info("Theme post planner: nothing to schedule (days_ahead=0)")
        return {'status': 'ok', 'planned': []}

    repeat_days = cfg.get('theme_post_repeat_days', 3)
    recent_themes = set()
    if repeat_days:
        recent_themes = cg_crud.get_scheduled_filter_ids(
            platform,
            (now - timedelta(days=int(repeat_days))).replace(tzinfo=None),
            (now + timedelta(days=int(days_ahead) + 1)).replace(tzinfo=None),
        )
        if recent_themes:
            log.info(
                f"Theme post planner: themes {sorted(recent_themes)} ran within "
                f"{repeat_days} days, excluded from rotation"
            )

    since = slots[0].replace(hour=0, minute=0, second=0, microsecond=0)
    until = slots[-1].replace(hour=23, minute=59, second=59, microsecond=0)
    if by_slot:
        scheduled = cg_crud.get_scheduled_times(platform, since, until)

        def is_taken(slot):
            return theme_post.slot_is_taken(slot, scheduled)
    else:
        taken_dates = cg_crud.get_scheduled_dates(platform, since, until)

        def is_taken(slot):
            return slot.date() in taken_dates

    planned, used_filter_ids = [], list(recent_themes)
    for slot in slots:
        if is_taken(slot):
            log.info(f"Theme post planner: {slot} already scheduled, skipping")
            continue

        if filter_set_id:
            result = theme_post.build_theme_post(
                filter_set_id=filter_set_id, target_date=slot.date()
            )
        else:
            tried = list(used_filter_ids)
            for _ in range(THEME_ATTEMPTS_PER_SLOT):
                result = theme_post.build_theme_post(
                    target_date=slot.date(), exclude_filter_ids=tried, slot_hour=slot.hour
                )
                if result.get('status') in ('ok', 'theme_review_failed') or not result.get('filter_set_id'):
                    break
                log.info(
                    f"Theme post planner: {slot.date()} — theme "
                    f"{result.get('theme')!r} skipped ({result.get('status')}), "
                    f"trying the next one"
                )
                tried.append(result['filter_set_id'])

        if result.get('status') != 'ok':
            log.info(
                f"Theme post planner: {slot.date()} not scheduled "
                f"({result.get('status')})"
            )
            planned.append({'date': str(slot.date()), **result})
            continue

        try:
            schedule = cg_crud.create_posting_schedule({
                'generated_post_id': result['id'],
                'scheduled_time': slot.astimezone(timezone.utc),
                'platform': platform,
            })
        except Exception as e:
            log.error(
                f"Theme post {result['id']} built but could not be scheduled for "
                f"{slot}: {e}"
            )
            planned.append({'date': str(slot.date()), 'status': 'schedule_failed',
                            'error': str(e), **result})
            continue

        result['schedule_id'] = schedule['id']
        used_filter_ids.append(result['filter_set_id'])
        if by_slot:
            scheduled.append(slot)
        planned.append({'date': str(slot.date()), 'time': slot.strftime('%H:%M'), **result})
        log.info(
            f"Theme post {result['id']} ({result.get('theme')!r}) scheduled for "
            f"{slot} ({platform})"
        )

    return {'status': 'ok', 'planned': planned}


@celery_app.task
def upload_image_to_s3(file_path: str):
    result = utils.process_image_from_url(image_url=file_path)
    return result


@celery_app.task
def upload_event_images_to_s3(event_ids: list = []):
    events = crud.get_events_missing_images(event_ids)

    for event in events:
        image_url = event.get('image', None)
        if not image_url:
            continue

        result = utils.process_image_from_url(image_url=image_url)
        crud.update_image_events(event['id'], result['url'], s3_key=result.get('key'))


# =============================================================================
# RAW TEXT EVENT EXTRACTION TASKS
# =============================================================================


def _promote_collected_telegram_events():
    ids = crud.get_telegram_promotion_ids()
    if not ids:
        return []
    try:
        model_label = current_embedding_model_label()
        embed_unembedded_events(table="not_approved", limit=len(ids), event_ids=ids)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        log.exception("Telegram promotion deferred: candidate embeddings unavailable")
        return []
    promoted = crud.promote_telegram_candidates(ids, model_label)
    if promoted:
        upload_event_images_to_s3.apply_async(args=[promoted])
    return promoted


@celery_app.task(soft_time_limit=300, time_limit=330)
def collect_telegram_candidates() -> dict[str, int]:
    """Collect and extract Telegram announcements for the API/digest pool."""
    cfg = settings.escraper_parameters.get('tg') or {}
    stats = dict(fetched=0, analyzed=0, added=0, promoted=0, failed=0,
                 input_tokens=0, output_tokens=0)
    limit = min(20, max(0, int(cfg.get('max_ai_posts', 20))))
    if not cfg.get('channels') or not cfg.get('enabled', True) or not limit:
        return stats

    lock = redis_client.lock(city_module.city_key('tg:collect'), timeout=360)
    if not lock.acquire(blocking=False):
        return stats
    try:
        now = get_msk_today()
        tz = pytz.timezone(settings.timezone)
        days = int(cfg.get('days', 3))
        scraped_posts = events.run_scraper('tg', days)
        known_ids = {
            row['event_id']
            for row in crud.find_events_by_event_ids([post.event_id for post in scraped_posts])
        }
        for post in scraped_posts:
            if not post.full_text:
                continue
            plain = BeautifulSoup(post.full_text, 'html.parser').get_text(' ', strip=True)
            if not plain or re.match(r'^\W*(?:розыгрыш\b|разыгрываем\b|конкурс на проходки)', plain, re.I):
                continue
            stats['fetched'] += 1
            if post.event_id in known_ids:
                continue
            published_at = post.from_date or now
            crud.create_not_approved_event({
                'event_id': post.event_id, 'source': 'TG', 'status': 'new',
                'title': post.title or plain[:100], 'full_text': post.full_text,
                'post': '', 'price': '', 'address': '',
                'url': post.url, 'ticket_url': '', 'image': post.image,
                'explored_date': published_at,
                # Raw messages have no event date; to_date bounds inbox retention.
                'to_date': published_at + timedelta(days=days),
            })
            known_ids.add(post.event_id)
        posts = crud.get_new_telegram_posts(now - timedelta(days=days), limit)
        extractor = RawTextEventExtractor() if posts else None
        for post in posts:
            reference = post['explored_date']
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=timezone.utc)
            result = extractor.analyze_text(
                post['full_text'][:6000],
                f"Telegram, {settings.city_name}, публикация от {reference.astimezone(tz).isoformat()}",
            )
            stats['analyzed'] += 1
            if result.tokens:
                stats['input_tokens'] += result.tokens.input_tokens
                stats['output_tokens'] += result.tokens.output_tokens
            if result.error:
                stats['failed'] += 1
                break
            candidates = {}
            for item in result.events if result.is_event else []:
                start = extractor._parse_datetime(item.from_date)
                if (start is None or tz.localize(start) <= now
                        or not isinstance(item.title, str) or not item.title.strip()):
                    continue
                end = extractor._parse_datetime(item.to_date)
                identity = f"{post['event_id'].lower()}:{item.title.casefold()}:{start.isoformat()}"
                event_id = f"TG-{blake2s(identity.encode(), digest_size=12).hexdigest()}"
                ticket_url = item.ticket_url if isinstance(item.ticket_url, str) else ''
                price_int = item.price_int
                if type(price_int) is not int or not 0 <= price_int < 2**31:
                    price_int = -1
                candidates[event_id] = dict(
                    event_id=event_id, title=item.title, post=item.prepared_text or '',
                    ticket_url=ticket_url if ticket_url.startswith(('https://', 'http://'))
                    and ticket_url in post['full_text'] else '',
                    from_date=tz.localize(start), to_date=tz.localize(max(start, end or start)),
                    address=item.address or '', category=item.category or '',
                    price=item.price or '', price_int=price_int,
                )
            stats['added'] += crud.complete_telegram_post(post['id'], list(candidates.values()))
        # Also retry existing candidates when there are no fresh source posts.
        stats['promoted'] = len(_promote_collected_telegram_events())
        log.info("Telegram collection for %s: %s", city_context.current_city(), stats)
        return stats
    finally:
        lock.release()


@celery_app.task
def extract_events_from_text(text: str, source: str, image: str = None):
    """
    Analyze raw text and save it to EventsNotApproved (status='new').

    Parameters
    ----------
    text : str
        Raw text (HTML or plain text) to analyze.
    source : str
        Source of the text (telegram, instagram, vk, etc.).
    image : str, optional
        Image URL.

    Returns
    -------
    dict
        Result with information about the created records.
    """
    log.info(f"Extracting events from text, source={source}")

    extractor = RawTextEventExtractor()
    result = extractor.analyze_and_save(text, source, image)

    # Recalculate score for created NotApproved events
    for eid in result.get("created_ids", []):
        crud.recalculate_event_score(eid, table="events_eventsnotapprovednew")

    log.info(
        f"Extraction result: is_event={result.get('is_event')}, "
        f"events_count={result.get('events_count', 0)}, "
        f"created_ids={result.get('created_ids', [])}"
    )

    return result


URL_SUBMIT_DAILY_LIMIT = 30
URL_RESULT_TTL = 3 * 24 * 3600


def _url_submit_allowed(submitted_by, limit) -> bool:
    """Per-sender daily cap for links sent by anyone through the bot."""
    if not submitted_by or not limit:
        return True
    key = f"url_submit:{submitted_by}:{get_msk_today():%Y%m%d}"
    count = redis_client.incr(key)
    if count == 1:
        redis_client.expire(key, 2 * 24 * 3600)
    return count <= limit


def _notify_url_submission(url, submitted_by, comment, summary):
    lines = [f"📥 Ссылка{f' от {submitted_by}' if submitted_by else ''}: {url}"]
    if comment:
        lines.append(f"Комментарий: {comment[:300]}")
    lines.append(f"Итог: {summary['status']} ({summary.get('method') or summary.get('error') or '-'})")
    for e in summary["events"]:
        when = (e.get("from_date") or "")[:16].replace("T", " ")
        lines.append(f"• {e['title']} — {when} · {e.get('price') or 'цена ?'}")
    for r in summary["existing"]:
        lines.append(f"= уже есть: {r['title']} (id {r['id']}, {r['status']})")
    for r in summary["rejected"]:
        lines.append(f"× {r.get('title') or r.get('note') or ''} — {r['reason']}")
    if summary.get("created_ids"):
        lines.append(f"Во входящих (pending): {summary['created_ids']}")
    dev_channel.send_text("\n".join(lines))


@celery_app.task(soft_time_limit=240)
def event_from_any_url(url: str, comment: str = None, submitted_by: str = None,
                       trusted: bool = False):
    """Any event page → events: untrusted go to NotApproved 'pending', trusted to the queue."""
    from davai_s_nami_bot.settings.settings_loader import settings

    cfg = (settings.features or {}).get("url_extractor") or {}
    if not trusted and not _url_submit_allowed(
        submitted_by, cfg.get("daily_limit_per_sender", URL_SUBMIT_DAILY_LIMIT)
    ):
        return {"status": "rate_limited", "url": url}

    cache_key = city_module.city_key(f"url_extract:{url.strip()}")
    cached = redis_client.get(cache_key)
    if cached and not trusted:
        summary = json.loads(cached)
        summary["cached"] = True
        return summary

    result = UrlEventExtractor().extract(url)
    existing = crud.find_events_by_event_ids([e["event_id"] for e in result.events])
    known = {r["event_id"] for r in existing}
    fresh = [e for e in result.events if e["event_id"] not in known]

    created_ids = []
    if fresh:
        if trusted:
            created_ids = crud.add_events_to_post(
                [events.BaseEvent(**e) for e in fresh], explored_date=get_msk_today()
            ) or []
        else:
            created_ids = crud.add_events(
                [events.BaseEvent(**e, status="pending") for e in fresh],
                explored_date=get_msk_today(),
            )

    if created_ids:
        status = "created"
    elif existing:
        status = "exists"
    elif result.rejected:
        status = "rejected"
    elif result.error:
        status = "failed"
    else:
        status = "not_found"
    summary = {
        **result.to_dict(),
        "status": status,
        "trusted": trusted,
        "created_ids": created_ids,
        "existing": existing,
    }
    summary["events"] = [e for e in summary["events"] if e["event_id"] not in known]
    log.info(
        f"event_from_any_url {url}: {status} method={result.method} "
        f"created={created_ids} tokens={result.tokens} error={result.error}"
    )
    if status != "failed" or not trusted:
        redis_client.setex(cache_key, URL_RESULT_TTL, json.dumps(summary, default=str))
    if cfg.get("notify", True):
        try:
            _notify_url_submission(url, submitted_by, comment, summary)
        except Exception as e:
            log.warning(f"event_from_any_url: dev notification failed: {e}")
    return summary


@celery_app.task
def process_not_approved_event(event_id: int):
    """
    Process an event from EventsNotApproved: AI analyzes full_text,
    enriches the record (title, address, price, category) and updates status.

    The event stays in EventsNotApproved:
    - is_event=true → status='extracted' (enriched, awaiting moderation)
    - is_event=false → status='not_event'

    Parameters
    ----------
    event_id : int
        ID of the record in EventsNotApproved.

    Returns
    -------
    dict
        Processing result.
    """
    log.info(f"Processing not approved event id={event_id}")

    extractor = RawTextEventExtractor()
    result = extractor.process_not_approved_event(event_id)

    log.info(f"Processing result: {result}")
    return result


@celery_app.task
def batch_process_not_approved_events(limit: int = 50, source: str = None):
    """
    Batch processing of events from EventsNotApproved (one by one via AI).
    Takes only sources in AI_SOURCES (telegram, instagram, vk).
    Enriches data and updates status: 'extracted' / 'not_event'.

    Parameters
    ----------
    limit : int
        Maximum number of events to process.
    source : str, optional
        Filter by source.

    Returns
    -------
    dict
        Processing statistics.
    """
    log.info(f"Batch processing not approved events, limit={limit}, source={source}")

    events_data = crud.get_not_approved_events_for_processing(limit=limit, source=source)

    if not events_data:
        log.info("No events to process")
        return {"processed": 0, "success": 0, "failed": 0, "not_events": 0}

    extractor = RawTextEventExtractor()
    stats = {"processed": 0, "success": 0, "failed": 0, "not_events": 0}

    for event_data in events_data:
        result = extractor.process_not_approved_event(event_data["id"])
        stats["processed"] += 1

        if result.get("success"):
            if result.get("is_event"):
                stats["success"] += 1
            else:
                stats["not_events"] += 1
        else:
            stats["failed"] += 1

    log.info(f"Batch processing complete: {stats}")
    return stats


@celery_app.task
def analyze_text_only(text: str, source: str = "unknown"):
    """
    Analyze raw text with AI without saving to the database.
    For testing and preview purposes only.

    Parameters
    ----------
    text : str
        Text for analysis.
    source : str
        source of the text (for logging and AI context).

    Returns
    -------
    dict
        Analysis result.
    """
    log.info(f"Analyzing text only, source={source}")

    extractor = RawTextEventExtractor()
    result = extractor.analyze_text(text, source)

    return result.to_dict()


@celery_app.task
def batch_process_not_approved_events_optimized(
    limit: int = 50, source: str = None, batch_size: int = 10
):
    """
    Optimized batch processing — sends multiple texts in a single AI request.
    Saves tokens by using one system message per batch.
    Updates statuses: 'extracted' / 'not_event'.

    Parameters
    ----------
    limit : int
        Maximum number of events to process.
    source : str, optional
        Filter by source.
    batch_size : int
        Batch size for the AI request (max 10).

    Returns
    -------
    dict
        Processing statistics.
    """
    log.info(
        f"Optimized batch processing, limit={limit}, source={source}, batch_size={batch_size}"
    )

    events_data = crud.get_not_approved_events_for_processing(limit=limit, source=source)

    if not events_data:
        log.info("No events to process")
        return {"processed": 0, "success": 0, "failed": 0, "not_events": 0, "batches": 0}

    extractor = RawTextEventExtractor()
    stats = {"processed": 0, "success": 0, "failed": 0, "not_events": 0, "batches": 0}

    # Split into batches
    for i in range(0, len(events_data), batch_size):
        batch = events_data[i : i + batch_size]
        stats["batches"] += 1

        log.info(f"Processing batch {stats['batches']}, size={len(batch)}")

        # Analyze the batch in a single request
        texts_for_ai = [{"id": e["id"], "text": e["text"]} for e in batch]
        results, batch_tokens = extractor.analyze_texts_batch(
            texts_for_ai, source=source or "mixed"
        )

        # Log tokens
        if batch_tokens:
            stats["input_tokens"] = (
                stats.get("input_tokens", 0) + batch_tokens.input_tokens
            )
            stats["output_tokens"] = (
                stats.get("output_tokens", 0) + batch_tokens.output_tokens
            )
            log.info(
                f"Batch tokens: input={batch_tokens.input_tokens}, output={batch_tokens.output_tokens}"
            )

        # Save results
        status_updates = []
        for idx, result in enumerate(results):
            event_data = batch[idx]
            if result.error:
                stats["failed"] += 1
                continue
            stats["processed"] += 1

            if result.is_event and result.events:
                # Enrich NotApproved with AI data (first event)
                try:
                    extracted = result.events[0]
                    enriched = {
                        "title": extracted.title,
                        "address": extracted.address,
                        "price": extracted.price,
                        "price_int": extracted.price_int,
                        "category": extracted.category,
                        "from_date": extractor._parse_datetime(extracted.from_date),
                        "to_date": extractor._parse_datetime(extracted.to_date),
                        "url": extracted.url,
                        "ticket_url": extracted.ticket_url,
                    }
                    status_updates.append(
                        {
                            "id": event_data["id"],
                            "status": "extracted",
                            "enriched": enriched,
                        }
                    )
                    stats["success"] += 1
                    log.info(f"Event {event_data['id']} enriched with AI data")
                except Exception as e:
                    log.error(f"Error enriching event {event_data['id']}: {e}")
                    stats["failed"] += 1
            else:
                status_updates.append({"id": event_data["id"], "status": "not_event"})
                stats["not_events"] += 1

        # Bulk update of statuses and enriched data
        if status_updates:
            crud.bulk_update_not_approved_status(status_updates)
            # Recalculate scores for enriched events
            for upd in status_updates:
                if upd["status"] == "extracted":
                    crud.recalculate_event_score(
                        upd["id"], table="events_eventsnotapprovednew"
                    )

    log.info(f"Optimized batch processing complete: {stats}")
    log.info(f"Total tokens used: input={stats.get('input_tokens', 0)}, output={stats.get('output_tokens', 0)}")
    return stats


@celery_app.task
def recalculate_scores_bulk(
    table: str = "events_eventsnotapprovednew", ids: list = None, force: bool = False
):
    """Resolve place_id (if missing) and recalculate score for events.

    - ids given              → recalculate those IDs (score always updated)
    - ids=None, force=False  → only where score IS NULL
    - ids=None, force=True   → all records in the table

    Parameters
    ----------
    table : str
        "events_events2post" or "events_eventsnotapprovednew"
    ids : list[int] | None
        Optional list of specific event IDs to process.
    force : bool
        If True and ids=None — recalculate all records, not just score IS NULL.
    """
    only_null = (ids is None) and (not force)
    log.info(f"recalculate_scores_bulk: table={table}, ids={ids}, force={force}, only_null={only_null}")
    result = crud.recalculate_scores_bulk(table=table, ids=ids, only_null=only_null)
    log.info(f"recalculate_scores_bulk done: {result}")
    return result


@celery_app.task
def update_adaptive_scoring(days: int = 30):
    """Weekly task: recalculate adaptive scoring from posted vs rejected events."""
    from davai_s_nami_bot.adaptive_scoring import (
        calculate_adaptive_config,
        save_to_redis,
    )
    from davai_s_nami_bot.settings.settings_loader import settings

    log.info(f"update_adaptive_scoring: collecting data for last {days} days")
    data = crud.get_adaptive_scoring_data(days=days)
    pos_count = len(data["positive"])
    neg_count = len(data["negative"])
    log.info(f"update_adaptive_scoring: {pos_count} positive, {neg_count} negative events")

    if pos_count < 10 or neg_count < 10:
        log.warning("Not enough data for adaptive scoring, skipping")
        return {
            "status": "skipped",
            "reason": "insufficient_data",
            "positive": pos_count,
            "negative": neg_count,
        }

    base_config = getattr(settings, "scoring", {})
    adaptive = calculate_adaptive_config(data["positive"], data["negative"], base_config)
    save_to_redis(redis_client, adaptive)

    log.info(
        f"update_adaptive_scoring done: {adaptive.get('source_scores', {})} sources, "
        f"{adaptive.get('suggested_category_scores', {})} categories (suggested only)"
    )
    return {
        "status": "ok",
        "positive": pos_count,
        "negative": neg_count,
        "adaptive_source_scores": adaptive.get("source_scores"),
        "suggested_category_scores": adaptive.get("suggested_category_scores"),
        "suggested_boost": adaptive.get("suggested_boost_keywords"),
        "suggested_penalty": adaptive.get("suggested_penalty_keywords"),
    }


@celery_app.task
def catch_up_daily_tasks():
    """Safety net for missed daily beat firings (e.g. due to container restart).

    For each task in `_daily_task_schedule()` whose MSK scheduled time has
    already passed today: if no completion marker is set in Redis, queue it.
    A task that ran (success OR error) sets its marker via the `task_postrun`
    signal, so a failing job is NOT retried — operator decides.

    The Redis SET ... NX claim makes the catch-up itself idempotent: if two
    catch-up runs overlap, only the first queues the missing task.
    """
    now_msk = get_msk_today()
    today = now_msk.date()
    queued = []
    skipped = []

    for task_name, hour, minute, weekdays, task_kwargs in _daily_task_schedule():
        if weekdays is not None and now_msk.isoweekday() not in weekdays:
            continue
        scheduled = now_msk.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now_msk < scheduled + _CATCH_UP_GRACE:
            continue

        key = _daily_marker_key(task_name, today)
        legacy_ran = any(
            redis_client.exists(legacy)
            for legacy in _legacy_daily_marker_keys(task_name, today)
        )
        claimed = not legacy_ran and redis_client.set(
            key, 'catch_up_queued', ex=_DAILY_MARKER_TTL, nx=True
        )
        if not claimed:
            skipped.append(task_name)
            continue

        log.warning(
            f"catch_up_daily_tasks: {task_name} missed today's slot "
            f"{hour:02d}:{minute:02d} MSK, firing now (kwargs={task_kwargs})"
        )
        celery_app.send_task(task_name, kwargs=task_kwargs)
        queued.append(task_name)

    log.info(
        f"catch_up_daily_tasks done: queued={queued}, "
        f"skipped={len(skipped)} already-tracked"
    )
    return {'queued': queued, 'skipped_count': len(skipped)}


@celery_app.task
def rebalance_channel_queue(dry_run=True):
    """Compatibility task for requests queued before scheduler consolidation."""
    return crud.schedule_channel_events(dry_run=dry_run)
