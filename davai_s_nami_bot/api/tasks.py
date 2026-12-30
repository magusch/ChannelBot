import asyncio
import json
import time

from celery import states
from celery.result import AsyncResult
from fastapi import APIRouter, Depends, Query, Request

from ..celery_app import celery_app, redis_client
from .dependencies import verify_token, serialize_datetime, log_api_request
from .schemas import (
    EventUrlRequest,
    NewEventFromSitesRequest,
    RecalculateScoresRequest,
    TaskResponse,
)

router = APIRouter(
    prefix="/tasks",
    tags=["Tasks"],
    dependencies=[Depends(verify_token)],
)


@router.post("/schedule-update-events/", response_model=TaskResponse,
              summary="Update events",
              description="Scrape and process events from approved and not_approved organizations.")
async def update_events(request: Request):
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.update_events',
    )
    return TaskResponse(message='Task Update events added to queue', task_id=task.id)


@router.post("/schedule-full-update/", response_model=TaskResponse,
              summary="Full update",
              description="Full cycle: scraping → scoring → processing. Calls subtasks: update_parameters, is_empty_check, move_approved, events_from_url, update_events.")
async def full_update(request: Request):
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.full_update',
    )
    return TaskResponse(message='Task Full Update added to queue', task_id=task.id)


@router.post("/get-event-from-url/", response_model=TaskResponse,
              summary="Event by URL",
              description="Scrape an event from a direct link to the source.")
async def event_from_url(body: EventUrlRequest, request: Request):
    await log_api_request(request, body.model_dump())

    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.events_from_url',
        args=[body.event_url],
    )
    return TaskResponse(message='Task updating from url added to queue', task_id=task.id)


@router.post("/new-event-from-sites/", response_model=TaskResponse,
              summary="Scrape from sites",
              description="Start scraping events from the specified source sites. Sources: timepad, radario, ticketscloud, qtickets, mts, kassir, afisha, yandex, culture, cfg, vk, telegram, tripster (tripster is excluded from \"all\" and must be named explicitly).")
async def new_event_from_sites(body: NewEventFromSitesRequest):
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.update_event_from_sites',
        args=[body.sites, body.days],
    )
    return TaskResponse(message='Task for escrape new event from sites added to queue', task_id=task.id)


# Long-poll knobs for GET /tasks/status/{task_id}?wait=N.
STATUS_MAX_WAIT_SEC = 30
STATUS_POLL_INTERVAL_SEC = 0.1


def _task_status(task_id: str) -> tuple[bool, dict]:
    """Read the task state once. Returns (is_final, response body)."""
    result = AsyncResult(task_id, app=celery_app)
    state = result.state
    if state == states.SUCCESS:
        params = redis_client.get(task_id)
        if params:
            redis_client.setex(params, 60 * 60, json.dumps(result.result, default=serialize_datetime))
        return True, {"status": "success", "result": result.result}
    if state == states.FAILURE:
        return True, {"status": "failure", "error": str(result.info)}
    if state == states.RETRY:
        # result.info is the exception that triggered the retry (rate limit, API error).
        return False, {"status": state, "error": str(result.info)}
    # REVOKED is final too; PENDING/STARTED/RETRY are not.
    return state in states.READY_STATES, {"status": state}


@router.get("/status/{task_id}",
             summary="Task status",
             description=(
                 "Check the status of a Celery task. Returns: success (with result), "
                 "failure (with error), or the current state (PENDING/STARTED/RETRY/REVOKED; "
             ))
async def get_status(
    task_id: str,
    request: Request,
    wait: float = Query(0, ge=0, le=STATUS_MAX_WAIT_SEC,
                        description="Long-poll timeout in seconds (0 = answer immediately)"),
):
    deadline = time.monotonic() + wait
    while True:
        is_final, body = _task_status(task_id)
        if is_final or time.monotonic() >= deadline:
            return body
        # The client may have given up (bot timeout, user left) — stop polling.
        if await request.is_disconnected():
            return body
        await asyncio.sleep(min(STATUS_POLL_INTERVAL_SEC, max(deadline - time.monotonic(), 0)))


@router.delete("/{task_id}",
                summary="Cancel a task",
                description=(
                    "Revokes a Celery task. If the task is in PENDING/RETRY — it will "
                    "not be executed. If it is already running in a worker — the current "
                    "run will finish naturally (terminate=False), but further "
                    "automatic retries will not start. "
                    "Used by the frontend during fallback to local processing, "
                    "so that a server-side retry does not overwrite the local result in the DB."
                ))
async def cancel_task(task_id: str):
    celery_app.control.revoke(task_id)
    return {"status": "revoked", "task_id": task_id}


@router.post("/param/", response_model=TaskResponse,
              summary="Update parameters",
              description="Update DSN parameters from Redis.")
async def update_parameters():
    from .city import send_task_per_city

    task = send_task_per_city(
        celery_app, 'davai_s_nami_bot.celery_tasks.update_parameters',
    )
    return TaskResponse(message='Task PARAMETERS added to queue', task_id=task.id)


@router.get("/check-ai-balance/", response_model=TaskResponse,
             summary="Check AI balance",
             description="Check the balance of AI providers (OpenAI, Anthropic).")
async def check_ai_balance():
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.check_ai_balance',
    )
    return TaskResponse(message='Task check AI balance added to queue', task_id=task.id)


@router.post("/get-exhibitions/", response_model=TaskResponse,
              summary="Get exhibitions",
              description="Trigger the task that retrieves the current exhibitions.")
async def get_exhibitions(request: Request):
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.get_exhibitions_celery',
    )
    await log_api_request(request)
    return TaskResponse(message='GET Exhibitions', task_id=task.id)


@router.post("/recalculate-scores/", response_model=TaskResponse)
async def recalculate_scores(body: RecalculateScoresRequest, request: Request):
    """Recalculate scores (and resolve place_id) for events.

    - ids=null  → all events where score IS NULL
    - ids=[...] → only those specific IDs (regardless of current score)
    """
    await log_api_request(request, body.model_dump())
    if body.ids:
        from ..database.models import Events2Posts, EventsNotApproved
        from .city import enter_city_of

        model = Events2Posts if body.table == 'events_events2post' else EventsNotApproved
        await enter_city_of(model, body.ids)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.recalculate_scores_bulk',
        kwargs={"table": body.table, "ids": body.ids, "force": body.force},
    )
    msg = f'Recalculate scores queued for {len(body.ids)} events' if body.ids else 'Recalculate scores (null only) queued'
    return TaskResponse(message=msg, task_id=task.id)


@router.post("/update-adaptive-scoring/", response_model=TaskResponse)
async def update_adaptive_scoring(request: Request):
    """Trigger adaptive scoring recalculation (normally runs weekly)."""
    await log_api_request(request)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.update_adaptive_scoring',
    )
    return TaskResponse(message='Adaptive scoring update queued', task_id=task.id)


@router.post("/prepare-unprepared-events/", response_model=TaskResponse)
async def prepare_unprepared_events(request: Request):
    """AI preparation of events with is_ready=NULL."""
    await log_api_request(request)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.prepare_unprepared_events',
        kwargs={'limit': 15},
    )
    return TaskResponse(message='Prepare unprepared events queued', task_id=task.id)


@router.post("/auto-promote-by-score/", response_model=TaskResponse)
async def auto_promote_by_score(request: Request):
    """Move high-scoring events from NotApproved to Events2Posts."""
    await log_api_request(request)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.auto_promote_by_score',
        kwargs={'min_score': 70, 'limit': 20},
    )
    return TaskResponse(message='Auto-promote by score queued', task_id=task.id)


@router.post("/distribute-event-queue/", response_model=TaskResponse)
async def distribute_event_queue(request: Request):
    """Run the shared channel scheduler (legacy endpoint name)."""
    await log_api_request(request)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.distribute_event_queue',
        kwargs={},
    )
    return TaskResponse(message='Distribute event queue queued', task_id=task.id)


@router.post("/auto-moderate-mid-score/", response_model=TaskResponse)
async def auto_moderate_mid_score(request: Request):
    """AI moderation of mid-score events (40-69)."""
    await log_api_request(request)
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.auto_moderate_mid_score_events',
        kwargs={'min_score': 40, 'max_score': 69, 'sample_size': 10},
    )
    return TaskResponse(message='Auto-moderate mid-score queued', task_id=task.id)


@router.post("/geocode-places/", response_model=TaskResponse,
             summary="Geocode places",
             description="Batch geocode missing places in the current city via Celery worker.")
async def geocode_places_task(request: Request, limit: int = 200, force_retry: bool = False):
    await log_api_request(request, {'limit': limit, 'force_retry': force_retry})
    task = celery_app.send_task(
        'davai_s_nami_bot.celery_tasks.geocode_places',
        kwargs={'limit': limit, 'force_retry': force_retry},
    )
    return TaskResponse(message='Geocode places task queued', task_id=task.id)


@router.get("/adaptive-scoring/")
async def get_adaptive_scoring():
    """View current adaptive scoring config from Redis."""
    from davai_s_nami_bot.adaptive_scoring import load_from_redis
    from davai_s_nami_bot.celery_app import redis_client
    adaptive = load_from_redis(redis_client)
    if not adaptive:
        return {"status": "no_adaptive_config", "message": "Not calculated yet or expired"}
    return adaptive
