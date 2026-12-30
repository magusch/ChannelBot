import json
import tempfile
from datetime import datetime, timezone

from fastapi import APIRouter, Request, Depends, Response
from fastapi.concurrency import run_in_threadpool
from fastapi import HTTPException, status

from ..pydantic_models import EventOut, EventRequestParameters, EventFeedParameters
from ..celery_app import redis_client
from .. import crud, clients, utils
from ..database.models import Events2Posts
from .city import city_of, enter_city_of, use_city
from .dependencies import (
    verify_token,
    get_cache_key,
    serialize_datetime,
    log_api_request,
    track_request,
)
from .schemas import BulkCreatePostRequest, SimilarEventsResponse
from ..services.content import queue_embeddings

router = APIRouter(prefix="/events", tags=["Events"])


@router.get("/{event_id}", response_model=EventOut)
def get_event(event_id: int, request: Request):
    """Retrieve event details by event ID."""
    track_request(request, {"ids": [event_id]})
    with use_city(city_of(Events2Posts, [event_id])):
        event = crud.get_event_by_id(event_id=event_id)
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found"
        )
    return event


@router.post(
    "/valid/",
    dependencies=[Depends(verify_token)],
    summary="List events by filters",
    description="Retrieve events with filters: date, category, place, price, status. Cached for 10 min.",
)
async def get_valid_events(body: EventRequestParameters, request: Request):
    data = body.model_dump(mode='json')
    cache_key = get_cache_key(data)
    cached_data = redis_client.get(cache_key)

    await log_api_request(request, data)

    if cached_data:
        return {
            "status": "success",
            "message": 'cached',
            "result": json.loads(cached_data),
        }

    params = body.with_defaults()

    result = await run_in_threadpool(crud.get_events_by_date_and_category, params)
    redis_client.setex(cache_key, 60 * 10, json.dumps(result, default=serialize_datetime))
    return {"status": "success", "result": result}


@router.post(
    "/feed/",
    dependencies=[Depends(verify_token)],
    summary="Diversified event feed",
    description="Like /valid/ but the result is balanced across categories and dates "
    "(ranked by score desc), so a single day/category can't swamp the feed. "
    "Extra params: per_category, per_day. Cached for 10 min.",
)
async def get_event_feed(body: EventFeedParameters, request: Request):
    data = body.model_dump(mode='json')
    cache_key = get_cache_key(data)
    cached_data = redis_client.get(cache_key)

    await log_api_request(request, data)

    if cached_data:
        return {
            "status": "success",
            "message": 'cached',
            "result": json.loads(cached_data),
        }

    params = body.with_defaults()

    result = await run_in_threadpool(
        crud.get_diverse_event_feed,
        params, per_category=params.per_category, per_day=params.per_day,
    )
    redis_client.setex(
        cache_key, 60 * 10, json.dumps(result, default=serialize_datetime)
    )
    return {"status": "success", "result": result}


@router.post(
    "/make_post/",
    dependencies=[Depends(verify_token)],
    summary="Generate a post from data",
    description="Accepts a dict with event data, returns a ready-made post. Does not save to DB.",
)
def make_post(event: dict):
    result = crud.make_post_from_dict(event_data=event)
    return {"status": "success", "result": result}


@router.post(
    "/bulk_create_post/",
    dependencies=[Depends(verify_token)],
    summary="Bulk generate posts (+ optional save)",
    description="Bulk variant of /make_post. Body: {events: [...], save: bool, status?: str}. "
    "Per-event: resolves place, generates markdown, resolves category, parses price. "
    "save=true also inserts rows into Events2Posts. Per-event errors do not abort the batch.",
)
def bulk_create_post(body: BulkCreatePostRequest):
    results = crud.bulk_make_and_save_posts(
        events_data=body.events,
        save=body.save,
        status=body.status,
    )
    queue_embeddings(results)
    return {"status": "success", "result": results, "count": len(results)}


@router.post(
    "/remake_post/{event_id}",
    dependencies=[Depends(verify_token)],
    summary="Regenerate event post",
    description="Generates a new post text. save=false — preview only, save=true — saves to DB.",
)
def remake_post(event_id: int, save: bool = False):
    with use_city(city_of(Events2Posts, [event_id])):
        result = crud.remake_event_post(event_id=event_id, save=save)
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found"
        )
    return {"status": "success", "result": result}


def _publish_event_now(event_id: int, city: str):
    with tempfile.TemporaryDirectory(prefix="channelbot-publish-") as directory:
        claim = crud.claim_event_for_posting(event_id, allowed_statuses=("ReadyToPost", "Error"))
        if claim["reason"] == "not_found":
            raise HTTPException(status_code=404, detail="Event not found")
        if claim["reason"]:
            raise HTTPException(status_code=409, detail="Event already published, publishing or ineligible")

        event = claim["event"]
        sending = False
        problem = "Could not initialize Telegram client"
        try:
            telegram = clients.Telegram()
            destination = telegram.constants["prod"]["destination_id"]
            problem = "No Telegram channel configured for this city"
            if not destination:
                raise ValueError(problem)
            problem = "Could not verify Telegram channel"
            chat = telegram._client.get_chat(destination)
            if chat.type != "channel":
                problem = "Configured Telegram destination is not a channel"
                raise ValueError(problem)
            if not (event.post or "").strip():
                problem = "Event has no post text"
                raise ValueError(problem)
            image_path = None
            if event.image or event.image_upload:
                problem = "Could not prepare the event image"
                image_path = utils.prepare_image(
                    event.image, s3_key=event.image_upload, name=f"{directory}/image"
                )
                if not image_path:
                    raise ValueError(problem)
            sending = True
            message = telegram.send_post(event=event, image_path=image_path)
        except Exception as exc:
            # Only a definite rejection permits a retry after starting the send.
            result = getattr(exc, "result_json", None) or {}
            rejected = result.get("error_code") in (400, 401, 403, 404, 413, 429)
            if sending and not rejected:
                problem = "Telegram delivery outcome is unknown. Check the channel before retrying."
                state = "Publishing"
            else:
                problem = result.get("description") or problem
                state = "Error"
            crud.update_event_posting_state(event.id, state, error_message=problem)
            raise HTTPException(status_code=502, detail=problem) from exc

        try:
            saved = crud.update_event_posting_state(
                event.id, "Posted", post_date=datetime.now(timezone.utc)
            )
            if not saved:
                raise RuntimeError("Event disappeared")
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Telegram published message {message.message_id}, but saving failed. Do not retry.",
            ) from exc

    link = telegram.channel_link
    return {
        "status": "success",
        "event_id": event_id,
        "city": city,
        "message_id": message.message_id,
        "post_url": f"{link}/{message.message_id}" if link else str(message.message_id),
    }


@router.post(
    "/{event_id}/publish-now",
    dependencies=[Depends(verify_token)],
    summary="Publish an event now",
    description="Immediately publish an event to the Telegram channel of its city.",
)
async def publish_event_now(event_id: int, request: Request, city: str):
    if not city.strip():
        raise HTTPException(status_code=400, detail="city is required")
    await log_api_request(request, {"event_id": event_id, "city": city})
    resolved_city = await enter_city_of(Events2Posts, [event_id])
    if resolved_city != city.strip().lower():
        raise HTTPException(status_code=400, detail="city does not match event")
    return await run_in_threadpool(_publish_event_now, event_id, resolved_city)


@router.get(
    "/{event_id}/similar",
    response_model=SimilarEventsResponse,
    dependencies=[Depends(verify_token)],
    summary="Find similar events by embedding",
    description="Returns events whose embedding is closest (cosine distance) "
    "to the given event among publicly-valid Events2Posts. "
    "Source event is excluded. Only events embedded by the same "
    "model are compared. Cached for 10 min.\n\n"
    "If the source event has no embedding yet, dispatches a Celery "
    "embed task and returns 202 with {status: 'pending', task_id}. "
    "Client should poll /tasks/status/{task_id} then re-request.",
)
async def get_similar_events(event_id: int, request: Request, limit: int = 10):
    if limit < 1 or limit > 50:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="limit must be between 1 and 50",
        )

    await enter_city_of(Events2Posts, [event_id])
    cache_key = f"similar_events_{event_id}_{limit}"
    cached_data = redis_client.get(cache_key)
    await log_api_request(request, {"event_id": event_id, "limit": limit})

    if cached_data:
        return {
            "status": "success",
            "message": "cached",
            "result": json.loads(cached_data),
        }

    result = await run_in_threadpool(crud.find_similar_events, event_id=event_id, limit=limit)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found",
        )

    # Source has no embedding yet — dispatch a Celery embed task and tell the client to retry.
    if result.get('request', {}).get('reason') == 'no_embedding':
        from ..celery_tasks import embed_single_event

        task = embed_single_event.delay(event_id)
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            content=json.dumps(
                {
                    "status": "pending",
                    "task_id": task.id,
                    "result": result,
                    "message": "Source event has no embedding; embedding task dispatched. "
                    "Poll /tasks/status/{task_id} then retry this endpoint.",
                },
                default=serialize_datetime,
            ),
            media_type="application/json",
        )

    redis_client.setex(
        cache_key, 60 * 10, json.dumps(result, default=serialize_datetime)
    )
    return {"status": "success", "result": result}


@router.post(
    "/valid/{event_id}",
    dependencies=[Depends(verify_token)],
    summary="Event by ID (cached)",
    description="Retrieve an event by ID. Cached for 10 min.",
)
async def get_valid_event_by_id(event_id: int, request: Request):
    await log_api_request(request, {"ids": [event_id]})
    await enter_city_of(Events2Posts, [event_id])

    cached_data = redis_client.get(f"event_{event_id}")
    if cached_data:
        return {
            "status": "success",
            "message": 'cached',
            "result": json.loads(cached_data),
        }

    data = {"ids": [event_id]}

    params = EventRequestParameters(**data).with_defaults()
    result = await run_in_threadpool(crud.get_events_by_date_and_category, params)
    redis_client.setex(
        f"event_{event_id}", 60 * 10, json.dumps(result, default=serialize_datetime)
    )

    return {"status": "success", "result": result}


@router.post('/schedule/channel/', dependencies=[Depends(verify_token)])
def schedule_channel(dry_run: bool = True, reselect: bool = False):
    """Preview or apply the city channel schedule, including capacity routing."""
    return crud.schedule_channel_events(dry_run=dry_run, reselect=reselect)
