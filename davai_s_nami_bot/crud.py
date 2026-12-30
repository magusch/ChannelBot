import json
import logging
import math
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import and_, asc, desc, exc, func, or_
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import joinedload, load_only
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.types import Date

from .adaptive_scoring import load_from_redis, merge_adaptive_config
from .city_context import current_city, is_city_set, use_city
from .core.security import get_password_hash, verify_password
from .database.database_orm import db_session, orm_to_dict
from .database.models import (
    ApiRequestLog,
    Category,
    District,
    DistrictKeyword,
    DsnBotEvents,
    DsnUser,
    DsnUserEvent,
    Events2Posts,
    EventsNotApproved,
    Exhibitions,
    Place,
    PlaceKeyword,
    PostingTime,
    SubCategory,
)
from .events import Event
from .helper.mid_score_filter import organizer_key
from .helper.page_event import editorial_source_host
from .helper.place_match import PlaceIndex
from .helper.post_helper import NIGHT_END_HOUR
from .pydantic_models import UserCreate, UserUpdate
from .scoring import (
    CATEGORY_ID_TO_NAME,
    calculate_score,
    has_source_conflict,
    routing_locked,
    parse_breakdown,
    resolve_category_id,
    title_containment,
)
from .settings.settings_loader import settings

log = logging.getLogger(__name__)

MODEL_REGISTRY = {
    "events_events2post": Events2Posts,
    "events_eventsnotapprovednew": EventsNotApproved,
    # "events_eventsnotapprovedproposed": EventsNotApprovedProposed,
    "events_event": Event,
    'exhibitions': Exhibitions,
}

# Heavy / non-JSON-serializable columns excluded from default API responses.
# pgvector returns numpy.ndarray which json.dumps cannot encode.
_EVENT_EXCLUDED_DEFAULT_FIELDS = {
    'embedding',
    'embedding_model',
    'embedding_updated_at',
}


def _default_event_fields(model):
    return [
        c
        for c in model.__table__.columns.keys()
        if c not in _EVENT_EXCLUDED_DEFAULT_FIELDS
    ]


PLACE_SORT_COLUMNS = {
    'title': Place.place_name,
    'metro': Place.place_metro,
    'id': Place.id,
}

EVENT_SORT_COLUMNS = {
    'title': Events2Posts.title,
    'date': Events2Posts.to_date,
    'price': Events2Posts.price_int,
    'ad': Events2Posts.price,
    'score': Events2Posts.score,
    'id': Events2Posts.id,
}


def order_maping(model, order_by):
    """Resolve an ``order_by`` string ("field-direction") to ORDER BY clauses.

    Returns a list of clauses (primary first) so callers can pass it as
    ``.order_by(*clauses)``. For Events2Posts a deterministic tie-break is
    appended: date sorts fall back to ``score DESC`` (best first on the same
    day), all other sorts fall back to ``from_date ASC``.
    """
    if model == Place:
        order_mapping = PLACE_SORT_COLUMNS
        try:
            field, direction = order_by.split('-')
            column = order_mapping.get(field, model.id)
            primary = asc(column) if direction == 'asc' else desc(column)
        except ValueError:
            primary = asc(model.id)
        return [primary]
    elif model == Events2Posts:
        order_mapping = EVENT_SORT_COLUMNS

        try:
            field, direction = order_by.split('-')
            column = order_mapping.get(field, model.to_date)
            primary = asc(column) if direction == 'asc' else desc(column)
        except ValueError:
            field = 'date'
            primary = asc(model.to_date)

        # Deterministic tie-break so equal primaries keep a stable order.
        if field == 'date':
            tiebreak = desc(Events2Posts.score).nullslast()
        else:
            tiebreak = asc(Events2Posts.from_date)
        return [primary, tiebreak]
    else:
        return [asc(model.id)]


class _EventLastDay(FunctionElement):
    """Local calendar date of an event's last day, ignoring a night tail.

    SQL twin of ``post_helper.last_day``: a party 23:00-06:00 ends on the day
    it started, so a «what's on Saturday» query doesn't list Friday's night
    out. Only events shorter than a day are folded back (long ones often end at
    a date-only 00:00 UTC = 03:00 MSK, and that day is real), and never before
    the start.
    """

    type = Date()
    inherit_cache = True
    name = "event_last_day"


@compiles(_EventLastDay)
def _compile_event_last_day(element, compiler, **kw):
    # SQLite (tests): datetimes are stored naive, already in local time.
    date_from, date_to = (compiler.process(c, **kw) for c in element.clauses)
    return (
        f"CASE WHEN julianday({date_to}) - julianday({date_from}) >= 1 "
        f"THEN date({date_to}) "
        f"ELSE date(max({date_from}, datetime({date_to}, '-{NIGHT_END_HOUR} hours', '-1 minutes'))) END"
    )


@compiles(_EventLastDay, "postgresql")
def _compile_event_last_day_pg(element, compiler, **kw):
    # timestamptz is stored in UTC; the day boundary is local.
    tz = settings.timezone
    date_from, date_to = (compiler.process(c, **kw) for c in element.clauses)
    local_from = f"(({date_from}) AT TIME ZONE '{tz}')"
    local_to = f"(({date_to}) AT TIME ZONE '{tz}')"
    return (
        f"(CASE WHEN {local_to} - {local_from} >= interval '1 day' "
        f"THEN {local_to} "
        f"ELSE greatest({local_from}, {local_to} - interval '{NIGHT_END_HOUR} hours 1 minute') "
        f"END)::date"
    )


def event_last_day():
    return _EventLastDay(Events2Posts.from_date, Events2Posts.to_date)


def _apply_event_filters(query, params):
    """Apply the shared valid-events filters (status/ids/date/category/place/price).

    Returns ``(query, dict_requests)``. Used by both the plain listing and the
    diverse feed so the publicly-valid predicate stays in one place.
    """
    if params.status != 'all':
        query = query.filter(
            Events2Posts.status.in_(('Posted', 'OnlyApi'))
            | ((Events2Posts.status == 'ReadyToPost') & Events2Posts.is_ready)
        )

    dict_requests = {}
    if params.ids:
        query = query.filter(Events2Posts.id.in_(params.ids))
        dict_requests['ids'] = params.ids
    else:
        query = query.filter(event_last_day() >= params.date_from.date())
        dict_requests['date_from'] = params.date_from

        if params.date_to:
            query = query.filter(
                func.date(Events2Posts.from_date) <= params.date_to.date()
            )
            dict_requests['date_to'] = params.date_to

        if params.category:
            positive_categories = [c for c in params.category if c > 0]
            negative_categories = [abs(c) for c in params.category if c < 0]

            if positive_categories:
                query = query.filter(
                    Events2Posts.main_category_id.in_(positive_categories)
                )
            elif negative_categories:
                query = query.filter(
                    ~Events2Posts.main_category_id.in_(negative_categories)
                )

            dict_requests['category'] = params.category

        if params.place:
            positive_places = [c for c in params.place if c > 0]
            negative_places = [abs(c) for c in params.place if c < 0]

            if positive_places:
                query = query.filter(Events2Posts.place_id.in_(positive_places))
            elif negative_places:
                query = query.filter(~Events2Posts.place_id.in_(negative_places))

            dict_requests['place'] = params.place

        if params.price_max:
            query = query.filter(Events2Posts.price_int.between(0, params.price_max))
            dict_requests['price_max'] = params.price_max

    return query, dict_requests


def _event_to_dict(event, fields):
    """Serialize an Events2Posts row to the API dict shape (with place block)."""
    event_data = {field: getattr(event, field) for field in fields}
    if event.place:
        event_data['address'] = (
            f"{event.place.place_name}, {event.place.place_address}, м.{event.place.place_metro}"
        )
        event_data["place"] = {
            "id": event.place.id,
            "place_name": event.place.place_name,
            "place_address": event.place.place_address,
            "place_metro": event.place.place_metro,
        }
    return event_data


@db_session
def get_events_by_date_and_category(db, params):
    sort_order = order_maping(Events2Posts, params.order_by)
    query = (
        db.query(Events2Posts)
        .options(joinedload(Events2Posts.place))
        .order_by(*sort_order)
    )

    query, dict_requests = _apply_event_filters(query, params)
    if params.ids:
        query = query.execution_options(all_cities=True)

    total_count = query.count()
    if params.limit:
        query = query.limit(params.limit)
        dict_requests['limit'] = params.limit
        if params.page:
            query = query.offset(params.page * params.limit)
            dict_requests['page'] = params.page

    events = query.all()

    fields = params.fields or _default_event_fields(Events2Posts)
    event_dict_list = [_event_to_dict(event, fields) for event in events]

    if params.fields:
        dict_requests['fields'] = params.fields

    return {
        'events': event_dict_list,
        'total_count': total_count,
        'request': dict_requests,
    }


def _event_field(event, name, default=None):
    """Read ``name`` off an event that may be an ORM row or a plain dict."""
    if isinstance(event, dict):
        value = event.get(name, default)
    else:
        value = getattr(event, name, default)
    return default if value is None else value


def _event_day(event):
    """Calendar day of an event's start, or None when it has no start date."""
    d = _event_field(event, 'from_date')
    if d is None:
        return None
    return d.date() if hasattr(d, 'date') else d


def _auto_per_day(pool, limit):
    """Default per-day cap: spread ``limit`` events over the distinct days present."""
    distinct_days = {d for d in (_event_day(e) for e in pool) if d is not None}
    num_days = max(len(distinct_days), 1)
    return max(1, math.ceil((limit or len(pool) or 1) / num_days))


def _score_sort_key(event):
    """Sort key for score-desc (soonest first on ties)."""
    return (
        -(_event_field(event, 'score', 0) or 0),
        _event_day(event) or datetime.max.date(),
    )


_FEED_STATUS_PRIORITY = {'Posted': 0, 'ReadyToPost': 1, 'OnlyApi': 2}
_FEED_STATUS_DEFAULT_RANK = 3


def _status_rank(event, priority=None):
    """Feed tier of an event by status (lower = higher in the feed)."""
    priority = priority or _FEED_STATUS_PRIORITY
    return priority.get(_event_field(event, 'status'), _FEED_STATUS_DEFAULT_RANK)


def _feed_sort_key(event, status_priority=None):
    """Page-display sort key: status tier first, then score-desc."""
    return (_status_rank(event, status_priority),) + _score_sort_key(event)


def _diverse_order(pool, per_category=None, per_day=None):
    """Full deterministic diverse ordering of ``pool`` (best-first, no truncation).

    Walks a score-desc-ordered ``pool`` and emits every event exactly once, in an
    order that front-loads variety: an event is placed in the earliest pass whose
    caps it still fits.

    * ``per_category`` — max events sharing a ``main_category_id`` before the cap
      relaxes (None = no cap). Stops one category swamping the front of the feed.
    * ``per_day`` — max events on the same calendar day before relaxing
      (None = no cap). Spreads the front of the feed across dates.

    Three passes: (both caps) → (relax day) → (relax all). Because the ordering is
    independent of any ``limit``/page, callers can slice it into stable pages with
    no duplicates or gaps between pages. Pure (no DB) — unit-tested.
    """
    pool = list(pool)
    if not pool:
        return []

    taken = set()
    cat_count = {}
    day_count = {}
    order = []

    def sweep(cat_cap, day_cap):
        for event in pool:
            if id(event) in taken:
                continue
            cat = _event_field(event, 'main_category_id')
            day = _event_day(event)
            if (
                cat_cap is not None
                and cat is not None
                and cat_count.get(cat, 0) >= cat_cap
            ):
                continue
            if (
                day_cap is not None
                and day is not None
                and day_count.get(day, 0) >= day_cap
            ):
                continue
            order.append(event)
            taken.add(id(event))
            if cat is not None:
                cat_count[cat] = cat_count.get(cat, 0) + 1
            if day is not None:
                day_count[day] = day_count.get(day, 0) + 1

    # Pass 1: honour both caps. Pass 2: relax the day spread. Pass 3: relax all.
    sweep(per_category, per_day)
    sweep(per_category, None)
    sweep(None, None)
    return order


def select_diverse_events(pool, limit, per_category=None, per_day=None):
    """Diverse pick of up to ``limit`` events from a score-desc-ordered ``pool``.

    Thin wrapper over :func:`_diverse_order`: takes the first ``limit`` of the
    diverse ordering, then re-sorts that slice score-desc (soonest first on ties)
    for presentation. ``per_day`` defaults to ``ceil(limit / distinct_days)`` so
    the selection spreads across dates. Pure (no DB) — unit-tested.
    """
    pool = list(pool)
    if not pool:
        return []
    if not limit or limit <= 0:
        limit = len(pool)
    if per_day is None:
        per_day = _auto_per_day(pool, limit)

    selected = _diverse_order(pool, per_category=per_category, per_day=per_day)[:limit]
    selected.sort(key=_score_sort_key)
    return selected


@db_session
def get_diverse_event_feed(
    db, params, per_category=None, per_day=None, pool_size=500, status_priority=None
):
    """Diversified, paginated feed: same filters as the plain listing, but the
    result is balanced across categories and dates instead of a flat score/date
    sort. Built for the bot, where a flat list overloads a single day and a pure
    score sort drops whole categories.

    A pool of up to ``pool_size`` publicly-valid events (top by score) is fetched,
    then ordered by ``(status tier, score-desc)`` — ``status_priority`` defaults to
    Posted → ReadyToPost → OnlyApi — and run through a single diverse pass
    (:func:`_diverse_order`). Because the pass fills each category/day slot in pool
    order, it takes Posted first, but reaches into lower tiers (ReadyToPost,
    OnlyApi) for categories/days that Posted does not cover — so a festival with no
    Posted instance still surfaces from OnlyApi instead of a gap. Posted still lead
    overall (earlier in the pool and in the page sort). Pagination slices that
    ordering by ``params.page``/``params.limit`` (page is 0-based, matching the
    plain listing), so pages never overlap or skip events; each page is re-sorted
    by ``(status tier, score-desc)`` for display. Note: pagination is bounded by
    ``pool_size`` — events past that cap are not reachable via later pages.
    """
    query = db.query(Events2Posts).options(joinedload(Events2Posts.place))
    query, dict_requests = _apply_event_filters(query, params)

    total_count = query.count()

    pool = (
        query.order_by(desc(Events2Posts.score).nullslast(), asc(Events2Posts.from_date))
        .limit(pool_size)
        .all()
    )
    if total_count > pool_size:
        log.warning(
            "get_diverse_event_feed: pool truncated to %s of %s matching events",
            pool_size,
            total_count,
        )

    limit = params.limit or 20
    page = params.page or 0
    offset = page * limit

    per_day_eff = per_day if per_day is not None else _auto_per_day(pool, limit)

    pool.sort(key=lambda e: _feed_sort_key(e, status_priority))
    order = _diverse_order(pool, per_category=per_category, per_day=per_day_eff)

    page_slice = order[offset : offset + limit]
    page_slice.sort(key=lambda e: _feed_sort_key(e, status_priority))

    fields = params.fields or _default_event_fields(Events2Posts)
    event_dict_list = [_event_to_dict(event, fields) for event in page_slice]

    dict_requests['limit'] = limit
    dict_requests['diverse'] = True
    dict_requests['diverse_total'] = len(order)
    if page:
        dict_requests['page'] = page
    if per_category is not None:
        dict_requests['per_category'] = per_category
    if per_day is not None:
        dict_requests['per_day'] = per_day
    if params.fields:
        dict_requests['fields'] = params.fields

    return {
        'events': event_dict_list,
        'total_count': total_count,
        'request': dict_requests,
    }


@db_session
def find_similar_events(db, event_id: int, limit: int = 10):
    """Find events semantically similar to the given one via pgvector cosine distance.

    Searches Events2Posts whose status is publicly-valid (Posted / OnlyApi /
    ReadyToPost+is_ready) — same filter as get_events_by_date_and_category.
    Source event itself is excluded.

    Only compares vectors made by the same embedding model — cross-provider
    vectors are not semantically comparable, so they are filtered out.

    Returns:
      - None if the source event does not exist.
      - {'events': [...], 'total_count': N, 'request': {...}}
        — with `distance` per event (0 = identical, 2 = opposite).
      - The same envelope but with 'reason': 'no_embedding' when the source
        event has no embedding yet (API layer dispatches a Celery embed task
        in that case).
    """
    source = db.query(Events2Posts).filter(Events2Posts.id == event_id).first()
    if source is None:
        return None
    if source.embedding is None or source.embedding_model is None:
        return {
            'events': [],
            'total_count': 0,
            'request': {'event_id': event_id, 'limit': limit, 'reason': 'no_embedding'},
        }

    distance = Events2Posts.embedding.cosine_distance(source.embedding).label('distance')

    rows = (
        db.query(Events2Posts, distance)
        .options(joinedload(Events2Posts.place))
        .filter(
            Events2Posts.id != event_id,
            Events2Posts.embedding.isnot(None),
            Events2Posts.to_date >= datetime.now(timezone.utc),
            Events2Posts.embedding_model == source.embedding_model,
            Events2Posts.status.in_(('Posted', 'OnlyApi'))
            | ((Events2Posts.status == 'ReadyToPost') & Events2Posts.is_ready),
        )
        .order_by(distance.asc())
        .limit(limit)
        .all()
    )

    default_fields = _default_event_fields(Events2Posts)
    events = []
    for event, dist in rows:
        event_data = {field: getattr(event, field) for field in default_fields}
        event_data['distance'] = float(dist)
        if event.place:
            event_data['address'] = (
                f"{event.place.place_name}, {event.place.place_address}, "
                f"м.{event.place.place_metro}"
            )
            event_data['place'] = {
                'id': event.place.id,
                'place_name': event.place.place_name,
                'place_address': event.place.place_address,
                'place_metro': event.place.place_metro,
            }
        events.append(event_data)

    return {
        'events': events,
        'total_count': len(events),
        'request': {
            'event_id': event_id,
            'limit': limit,
            'embedding_model': source.embedding_model,
        },
    }


def _semantic_rerank_config():
    """Re-rank weights from ``features.scoring.semantic_rerank`` (+ defaults).

    Weights need not sum to 1 — they define a ranking score, not a probability.
    """
    scoring_cfg = getattr(settings, "scoring", {}) or {}
    rr = scoring_cfg.get("semantic_rerank", {}) or {}
    return {
        "w_semantic": rr.get("w_semantic", 0.6),
        "w_quality": rr.get("w_quality", 0.25),
        "w_date": rr.get("w_date", 0.15),
        "w_keyword": rr.get("w_keyword", 0.1),
        "pool_multiplier": rr.get("pool_multiplier", 4),
        "date_halflife_days": rr.get("date_halflife_days", 14),
    }


def _keyword_hit(title, keywords):
    """True if any keyword (>=3 chars) appears as a substring of the title."""
    if not title or not keywords:
        return False
    low = title.lower()
    return any(len(k) >= 3 and k.lower() in low for k in keywords)


def _semantic_relevance(dist, score, from_date, title, keywords, now, cfg):
    """Blended relevance for re-ranking: semantic + quality + date + keyword.

    Pure function (no ORM/DB) so it's unit-testable. Weights come from ``cfg``
    (see :func:`_semantic_rerank_config`); they need not sum to 1.
    """
    semantic = max(0.0, 1.0 - dist / 2.0)  # cosine 0..2 → closeness 1..0
    if from_date is not None:
        halflife = max(1, cfg["date_halflife_days"])
        days = max(0, (from_date - now).days)  # today→0, decays after
        date_prox = 1.0 / (1.0 + days / halflife)
    else:
        date_prox = 0.0
    keyword = 1.0 if _keyword_hit(title, keywords) else 0.0

    blended = (
        cfg["w_semantic"] * semantic
        + cfg["w_date"] * date_prox
        + cfg["w_keyword"] * keyword
    )
    weight = cfg["w_semantic"] + cfg["w_date"] + cfg["w_keyword"]

    if score is not None:
        blended += cfg["w_quality"] * min(max(score / 100.0, 0.0), 1.0)
        weight += cfg["w_quality"]

    return blended * (weight and (cfg["w_semantic"] + cfg["w_quality"]
                                  + cfg["w_date"] + cfg["w_keyword"]) / weight)


def _collect_descendants(seed_ids, children_of):
    """All ids reachable downward from ``seed_ids`` via ``children_of`` (inclusive)."""
    result, stack = set(seed_ids), list(seed_ids)
    while stack:
        for child in children_of.get(stack.pop(), []):
            if child not in result:
                result.add(child)
                stack.append(child)
    return result


@db_session
def resolve_location_ladder(db, phrase, scope="venue", adjacency=None):
    """Narrow→broad rungs of ``Place`` ids for a free-text location phrase.

    Matching runs in Python (loads the small ``place_place`` table) so Cyrillic
    case-folding is reliable, unlike SQLite's ASCII-only ``lower()``.

    Rung 0 is the tightest match:
    - places whose name/address/alias contains the phrase (a whole complex —
      "Севкабель" → every "(Севкабель Порт)" venue), plus child points of a matched
      hub via ``main_place_id`` (a bar tagged only by ``main_place`` comes along);
    - places of the matched ``District`` and its descendant районы (source of
      truth, city-agnostic; resolved in BOTH scopes since the analyzer's
      venue/area guess for an area name like "Коломна" is unreliable);
    - for ``area`` scope only, a fuzzy metro proxy (metro(s) of the matched
      places or the phrase-as-metro, widened by the optional ``adjacency`` map).

    Each further rung climbs ONE level up the District tree (Коломна →
    Адмиралтейский район → …) so a caller can widen ONLY when the tight rung is
    empty, instead of jumping straight to the whole city. Expansion is strictly
    downward within a rung, so a small area never escalates up on its own.

    Rung shape: ``{"place_ids": [...], "widened_to": <parent district name|None>}``
    (rung 0 has ``widened_to=None``). Returns ``[]`` for an empty/too-short phrase.

    The hierarchy columns are Django-managed and may be empty or absent on a given
    city's DB — that path is guarded, so an unpopulated schema degrades to base
    name/metro matching. The caller also passes the raw phrase as a lexical filter
    over event text, so an empty rung is not fatal.
    """
    if not phrase:
        return []
    p = phrase.strip().lower()
    if len(p) < 3:
        return []

    rows = db.query(
        Place.id, Place.place_name, Place.place_address, Place.place_metro
    ).all()
    metro_of, by_metro, name_hits = {}, {}, set()
    for pid, name, addr, metro in rows:
        mlow = (metro or "").strip().lower()
        metro_of[pid] = mlow
        by_metro.setdefault(mlow, []).append(pid)
        if p in f"{name or ''} {addr or ''}".lower():
            name_hits.add(pid)

    for kw, pid in _load_place_keywords(db):
        klow = kw.lower()
        if len(klow) >= 3 and (p in klow or klow in p):
            name_hits.add(pid)

    # Complex children + district tree — guarded so a DB without the (Django-
    # managed) hierarchy, or with it empty, degrades to base name/metro matching.
    children_of, by_district = {}, {}
    d_name, d_parent, d_children, matched_districts = {}, {}, {}, set()
    try:
        for pid, mpid, did in db.query(
            Place.id, Place.main_place_id, Place.district_id
        ).all():
            if mpid is not None:
                children_of.setdefault(mpid, []).append(pid)
            if did is not None:
                by_district.setdefault(did, []).append(pid)
        for did, dn, parent_id in db.query(
            District.id, District.name, District.parent_id
        ).all():
            d_name[did] = dn
            d_parent[did] = parent_id
            d_children.setdefault(parent_id, []).append(did)
            low = (dn or "").lower()
            if low and (p in low or low in p):
                matched_districts.add(did)
        for kw, did in db.query(
            DistrictKeyword.district_keyword, DistrictKeyword.district_id
        ).all():
            klow = kw.lower()
            if len(klow) >= 3 and (p in klow or klow in p):
                matched_districts.add(did)
    except Exception:
        log.warning(
            "resolve_location_ladder: place/district hierarchy unavailable; "
            "using base name/metro matching"
        )
        db.rollback()
        children_of, by_district = {}, {}
        d_name, d_parent, d_children, matched_districts = {}, {}, {}, set()

    # Rung 0 — tightest. Hub → its child points; matched district → its descendants.
    base = set(name_hits)
    for pid in name_hits:
        base.update(children_of.get(pid, []))
    for did in _collect_descendants(matched_districts, d_children):
        base.update(by_district.get(did, []))
    if scope == "area":
        target_metros = {metro_of[pid] for pid in name_hits if metro_of.get(pid)}
        if p in by_metro:
            target_metros.add(p)
        adjacency = adjacency or {}
        for m in list(target_metros):
            for nb in adjacency.get(m, []):
                target_metros.add(str(nb).strip().lower())
        for m in target_metros:
            base.update(by_metro.get(m, []))
    elif not base and p in by_metro:
        base.update(by_metro[p])  # phrase is a bare metro name ("у Спортивной")

    rungs = [{"place_ids": sorted(base), "widened_to": None}]

    # Climb the district tree, one broader rung per parent level.
    current, covered = set(matched_districts), set(base)
    while current:
        parents = {d_parent[d] for d in current if d_parent.get(d)}
        if not parents:
            break
        subtree_ids = set()
        for did in _collect_descendants(parents, d_children):
            subtree_ids.update(by_district.get(did, []))
        if subtree_ids - covered:
            names = ", ".join(sorted(d_name[pd] for pd in parents if d_name.get(pd)))
            rungs.append({"place_ids": sorted(subtree_ids), "widened_to": names})
            covered |= subtree_ids
        current = parents
    return rungs


@db_session
def resolve_location_place_ids(db, phrase, scope="venue", adjacency=None):
    """Tight (rung-0) place ids for a location phrase. See resolve_location_ladder."""
    ladder = resolve_location_ladder(db, phrase, scope=scope, adjacency=adjacency)
    return ladder[0]["place_ids"] if ladder else []


@db_session
def search_events_by_embedding(
    db,
    query_vector,
    embedding_model,
    *,
    date_from=None,
    date_to=None,
    category_ids=None,
    price_max=None,
    free_only=False,
    limit=10,
    max_distance=None,
    keywords=None,
    place_ids=None,
    location_text=None,
    rerank=True,
):
    """Vector search over Events2Posts with hard filters layered on top.

    Mirrors ``find_similar_events`` but ranks against an externally-supplied
    query vector (e.g. an embedded user query) instead of an event's own vector,
    and adds date/category/price filters the LLM extracted from the query.

    Only events embedded by ``embedding_model`` are compared — cross-provider
    vectors are not semantically comparable. Status filter matches the
    publicly-valid predicate used in ``get_events_by_date_and_category``.

    Date semantics match ``get_events_by_date_and_category``:
      - default (no ``date_from``): ``to_date >= now`` (drop already-finished).
      - ``date_from``: the event's last day (``event_last_day``, a single night
        into the small hours counts as its start day) is on/after it.
      - ``date_to``: ``from_date <= date_to`` (event starts on/before it).

    ``max_distance`` (optional) drops the trailing "nearest garbage" — an
    embedding always returns *something*, so a soft cutoff keeps results honest.

    Re-ranking (``rerank=True``, default): instead of returning the ``limit``
    nearest vectors, we pull a larger candidate pool (``pool_multiplier × limit``)
    within the same filters and re-order it by a blended relevance score —
    semantic closeness + event quality (``score``) + date proximity (sooner is
    livelier) + a keyword-in-title bonus. This surfaces a livelier set than raw
    cosine order. ``keywords`` feeds only that bonus; it never filters, so the
    result contract is unchanged. Weights come from
    ``features.scoring.semantic_rerank``.

    Datetimes in the returned event dicts are ISO strings: the caller is a Celery
    task whose result is JSON-serialized into the Redis backend.
    """
    distance = Events2Posts.embedding.cosine_distance(query_vector).label('distance')

    query = (
        db.query(Events2Posts, distance)
        .options(joinedload(Events2Posts.place))
        .filter(
            Events2Posts.embedding.isnot(None),
            Events2Posts.embedding_model == embedding_model,
            Events2Posts.status.in_(('Posted', 'OnlyApi'))
            | ((Events2Posts.status == 'ReadyToPost') & Events2Posts.is_ready),
        )
    )

    if date_from is not None:
        query = query.filter(event_last_day() >= date_from.date())
    else:
        query = query.filter(Events2Posts.to_date >= datetime.now(timezone.utc))
    if date_to is not None:
        query = query.filter(Events2Posts.from_date <= date_to)

    if category_ids:
        query = query.filter(Events2Posts.main_category_id.in_(category_ids))

    if free_only:
        query = query.filter(Events2Posts.price_int == 0)
    elif price_max is not None:
        query = query.filter(Events2Posts.price_int.between(0, price_max))

    # Location filter: union of resolved Place ids (name/address/alias/metro from
    # resolve_location_place_ids) and a lexical match on the event's own text —
    # so a venue mentioned only in the title/description is caught even when its
    # Place row lacks the complex name (e.g. a bar "in Севкабель" not tagged so).
    loc_clauses = []
    if place_ids is not None:
        loc_clauses.append(Events2Posts.place_id.in_(place_ids))
    if location_text:
        pat = f"%{location_text.strip()}%"
        loc_clauses.append(Events2Posts.title.ilike(pat))
        loc_clauses.append(Events2Posts.full_text.ilike(pat))
        loc_clauses.append(Events2Posts.address.ilike(pat))
    if loc_clauses:
        query = query.filter(or_(*loc_clauses))

    if max_distance is not None:
        query = query.filter(distance <= max_distance)

    cfg = _semantic_rerank_config()
    fetch_n = max(limit, limit * cfg["pool_multiplier"]) if rerank else limit
    rows = query.order_by(distance.asc()).limit(fetch_n).all()

    now = datetime.now(timezone.utc)
    scored = []
    for event, dist in rows:
        dist = float(dist)
        relevance = _semantic_relevance(
            dist, event.score, event.from_date, event.title, keywords, now, cfg
        )
        scored.append((event, dist, relevance))

    if rerank:
        # Higher relevance first; nearer vector breaks ties.
        scored.sort(key=lambda r: (-r[2], r[1]))
    scored = scored[:limit]

    default_fields = _default_event_fields(Events2Posts)
    events = []
    for event, dist, relevance in scored:
        event_data = {}
        for field in default_fields:
            value = getattr(event, field)
            event_data[field] = (
                value.isoformat() if isinstance(value, datetime) else value
            )
        event_data['distance'] = dist
        event_data['relevance'] = round(relevance, 4)
        if event.place:
            event_data['address'] = (
                f"{event.place.place_name}, {event.place.place_address}, "
                f"м.{event.place.place_metro}"
            )
            event_data['place'] = {
                'id': event.place.id,
                'place_name': event.place.place_name,
                'place_address': event.place.place_address,
                'place_metro': event.place.place_metro,
            }
        events.append(event_data)

    return {
        'events': events,
        'total_count': len(events),
        'request': {
            'limit': limit,
            'embedding_model': embedding_model,
            'date_from': date_from.isoformat() if date_from is not None else None,
            'date_to': date_to.isoformat() if date_to is not None else None,
            'category_ids': category_ids or [],
            'price_max': price_max,
            'free_only': free_only,
            'max_distance': max_distance,
            'place_ids': place_ids,
            'location_text': location_text,
            'rerank': rerank,
        },
    }


@db_session
def get_places(db, params):
    sort_order = order_maping(Place, params.order_by)
    query = db.query(Place).order_by(*sort_order)

    if params.ids:
        query = query.filter(Place.id.in_(params.ids))
    else:
        if params.metro:
            query = query.filter(Place.place_metro == params.metro)

        if params.limit:
            query = query.limit(params.limit)
            if params.page:
                query = query.offset(params.page * params.limit)

    places = query.all()
    result = [
        {
            field: getattr(place, field)
            for field in (params.fields or place.__table__.columns.keys())
        }
        for place in places
    ]
    return result


@db_session
def get_all_events(db):
    events = db.query(Events2Posts).all()
    result = [
        {column.name: getattr(event, column.name) for column in event.__table__.columns}
        for event in events
    ]
    return result


@db_session
def get_events_from_all_tables(db):
    """
    Get all events from all tables

    Returns:
        List of Event objects
    """
    tables = [Events2Posts, EventsNotApproved]
    events = []

    for table in tables:
        rows = db.query(table).all()
        events.extend([Event.from_database(event) for event in rows])

    return events


@db_session
def get_approved_events(db, params):
    query = db.query(Events2Posts)

    if params.ids:
        query = query.filter(Events2Posts.id.in_(params.ids))
    else:
        if params.date_from:
            query = query.filter(
                func.date(Events2Posts.from_date) <= params.date_from.date()
            )
        if params.date_to:
            query = query.filter(
                func.date(Events2Posts.to_date) <= params.date_to.date()
            )

        if params.limit:
            query = query.limit(params.limit)
            if params.page:
                query = query.offset(params.page * params.limit)

    events = query.all()

    event_dict_list = []

    for event in events:
        event_data = {
            field: getattr(event, field)
            for field in (params.fields or _default_event_fields(Events2Posts))
        }

        if event.place:
            event_data['address'] = (
                f"{event.place.place_name}, {event.place.place_address}, м.{event.place.place_metro}"
            )
            event_data["place"] = {
                "id": event.place.id,
                "place_name": event.place.place_name,
                "place_address": event.place.place_address,
                "place_metro": event.place.place_metro,
            }

        event_dict_list.append(event_data)

    return event_dict_list


@db_session
def get_unprepared_events(
    db,
    limit: int = 15,
    queue_head: int | None = None,
    nearest_count: int | None = None,
    nearest_pool_size: int | None = None,
    top_score_count: int | None = None,
    statuses: tuple = ("ReadyToPost",),
):
    """Select unprepared events (status=ReadyToPost, is_ready IS NULL) in 3 tiers:

    1. Queue head — events with lowest ``queue`` (next to be posted; catches up
       missed AI-prep so they're ready when their turn comes).
    2. Nearest by date — random sample from the ``nearest_pool_size`` upcoming
       events ordered by ``from_date``.
    3. Top score — fill remainder with highest ``score``.

    Tier sizes default to ``limit // 3`` each (so ``limit=15`` → 5 / 5 / 5).
    Pass explicit tier kwargs to override. Result is deduplicated across tiers
    and capped at ``limit``.
    """
    if queue_head is None:
        queue_head = limit // 3
    if nearest_count is None:
        nearest_count = limit // 3
    if top_score_count is None:
        top_score_count = max(0, limit - queue_head - nearest_count)
    if nearest_pool_size is None:
        nearest_pool_size = max(nearest_count * 3, 15)

    base_filters = [
        Events2Posts.is_ready.is_(None),
        Events2Posts.status.in_(tuple(statuses)),
        func.coalesce(Events2Posts.score_breakdown['fact_check']['status'].as_string(), '') != 'conflict',
        func.coalesce(Events2Posts.to_date, Events2Posts.from_date)
        >= datetime.now(timezone.utc),
    ]

    selected: list = []
    seen_ids: set = set()

    def _take(rows, cap=None):
        for row in rows:
            if cap is not None and len(selected) >= cap:
                break
            if row.id in seen_ids:
                continue
            seen_ids.add(row.id)
            selected.append(row)

    # Tier 1: queue head — events about to be posted that still need AI prep.
    if queue_head > 0:
        rows = (
            db.query(Events2Posts)
            .filter(*base_filters, Events2Posts.queue.isnot(None))
            .order_by(asc(Events2Posts.queue))
            .limit(queue_head)
            .all()
        )
        _take(rows, cap=limit)

    # Tier 2: random sample from nearest upcoming events by from_date.
    if nearest_count > 0 and len(selected) < limit:
        now = datetime.now(timezone.utc)
        filters = list(base_filters) + [
            Events2Posts.from_date.isnot(None),
            Events2Posts.from_date >= now,
        ]
        if seen_ids:
            filters.append(~Events2Posts.id.in_(seen_ids))
        pool = (
            db.query(Events2Posts)
            .filter(*filters)
            .order_by(asc(Events2Posts.from_date))
            .limit(nearest_pool_size)
            .all()
        )
        if pool:
            sample = random.sample(pool, min(nearest_count, len(pool)))
            _take(sample, cap=limit)

    # Tier 3: fill remainder with top-scoring events.
    if top_score_count > 0 and len(selected) < limit:
        remaining = limit - len(selected)
        filters = list(base_filters) + [Events2Posts.score.isnot(None)]
        if seen_ids:
            filters.append(~Events2Posts.id.in_(seen_ids))
        rows = (
            db.query(Events2Posts)
            .filter(*filters)
            .order_by(desc(Events2Posts.score))
            .limit(min(top_score_count, remaining))
            .all()
        )
        _take(rows, cap=limit)

    return _prep_event_dicts(selected)


def _prep_event_dicts(rows):
    """Event rows in the shape ``ai_update_event`` expects (address with the place)."""
    event_dict_list = []
    for event in rows:
        event_data = {
            field: getattr(event, field) for field in _default_event_fields(Events2Posts)
        }
        if event.place:
            event_data["source_address"] = event.address
            event_data["address"] = (
                f"{event.place.place_name}, {event.place.place_address}, "
                f"м.{event.place.place_metro}"
            )
        event_dict_list.append(event_data)
    return event_dict_list


@db_session
def get_unprepared_events_by_ids(db, event_ids, only_unprepared: bool = True):
    """The given events (by default only unprepared ones) shaped for ``ai_update_event``."""
    ids = [int(i) for i in event_ids or () if str(i).isdigit()]
    if not ids:
        return []
    query = db.query(Events2Posts).filter(Events2Posts.id.in_(ids))
    if only_unprepared:
        query = query.filter(Events2Posts.is_ready.is_(None))
    return _prep_event_dicts(query.all())


@db_session
def get_channel_editorial_backfill(db, limit: int):
    """Take a small sample of prepared cards from the same daily AI budget."""
    now = datetime.now(timezone.utc)
    event = Events2Posts
    risky_price = and_(event.source == 'YA', event.price_int >= 10000)
    rows = (
        db.query(event)
        .filter(
            event.status == 'ReadyToPost', event.is_ready.is_(True), event.to_date > now,
            or_(event.post_date.between(now, now + timedelta(days=7)), risky_price),
            event.score_breakdown['fact_check']['status'].as_string().is_(None),
        )
        .order_by(risky_price.desc(), event.post_date.asc().nulls_last(), event.id)
        .limit(30)
        .all()
    )
    selected = []
    if limit > 0:
        # One pre-v2 conflict can use an existing backfill slot, once (even if the
        # source is unavailable or AI fails). Never consume extra preparation budget.
        check = event.score_breakdown['fact_check']
        retry_rows = db.query(event).filter(
            event.status == 'ReadyToPost', func.nullif(event.post_url, '').is_(None),
            func.coalesce(event.to_date, event.from_date) > now,
            check['status'].as_string() == 'conflict',
            check['review_version'].as_integer().is_(None),
        ).order_by(event.from_date, event.id).limit(30).with_for_update(skip_locked=True).all()
        for row in retry_rows:
            bd = parse_breakdown(row.score_breakdown) or {}
            if routing_locked(bd) or bd.get('publications') or not editorial_source_host(row.url or ''):
                continue
            row.score_breakdown = {**bd, 'fact_check': {**bd['fact_check'], 'review_version': 2}}
            selected.append(row)
            break
    for row in rows:
        if routing_locked(row.score_breakdown):
            continue
        breakdown = parse_breakdown(row.score_breakdown) or {}
        has_source = editorial_source_host(row.url or '')
        if 'fact_check' not in breakdown and (has_source or 'editorial' not in breakdown):
            selected.append(row)
    return _prep_event_dicts(selected[:limit])


@db_session
def get_source_conflict_ids(db, event_ids):
    return {
        row.id for row in db.query(Events2Posts.id, Events2Posts.score_breakdown)
        .filter(Events2Posts.id.in_(event_ids))
        if has_source_conflict(row.score_breakdown)
    }


@db_session
def get_past_titles(db, lookback_days: int = 180):
    """``[(title, MSK day), …]`` of events that already took place in the window."""
    now = datetime.now(timezone.utc)
    rows = (
        db.query(Events2Posts.title, Events2Posts.from_date)
        .filter(
            Events2Posts.from_date >= now - timedelta(days=int(lookback_days)),
            Events2Posts.from_date < now,
        )
        .all()
    )
    msk = timezone(timedelta(hours=3))
    out = []
    for title, start in rows:
        if not title or start is None:
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        out.append((title, start.astimezone(msk).date()))
    return out


@db_session
def count_unprepared_events(db, statuses: tuple = ("ReadyToPost",)):
    """How many upcoming events still wait for AI prep — same predicate as
    ``get_unprepared_events``, without building the payload."""
    return (
        db.query(Events2Posts)
        .filter(
            Events2Posts.is_ready.is_(None),
            Events2Posts.status.in_(tuple(statuses)),
            func.coalesce(Events2Posts.to_date, Events2Posts.from_date)
            >= datetime.now(timezone.utc),
        )
        .count()
    )


@db_session
def get_event_id_by_prefix(db, site_prefix):
    """
    Get event ID by site name

    Args:
        site_prefix (str): The site prefix to search for event_id

    Returns:
        List[str] or None: The event ID if found, otherwise None
    """

    events_not_approved = (
        db.query(EventsNotApproved)
        .filter(EventsNotApproved.event_id.like(f'{site_prefix}-%'))
        .all()
    )
    event_ids = [event.event_id for event in events_not_approved]
    events_to_post = (
        db.query(Events2Posts)
        .filter(Events2Posts.event_id.like(f'{site_prefix}-%'))
        .all()
    )
    event_ids.extend([event.event_id for event in events_to_post])
    return event_ids


@db_session
def get_last_event_post_time(db, since, until):
    """Latest individual-event posting time in ``[since, until]``, or ``None``.
    """
    return (
        db.query(func.max(Events2Posts.post_date))
        .filter(
            Events2Posts.post_date.isnot(None),
            Events2Posts.post_date >= since,
            Events2Posts.post_date <= until,
        )
        .scalar()
    )


@db_session
def get_ready_to_post_events(db):
    """
    Get all events with 'ReadyToPost' status

    Returns:
        List of events with ReadyToPost status
    """
    events = db.query(Events2Posts).filter(Events2Posts.status == 'ReadyToPost').all()

    # Convert SQLAlchemy objects to Event objects
    result = [Event.from_database(event) for event in events]

    return result


@db_session
def get_event_to_post_now(db, require_prepared=False):
    """
    Get events that are ready to post and scheduled within 5 minutes of current time

    Returns:
        List of events ready to post now
    """
    now = datetime.now(timezone.utc)
    if get_posting_slots(db=db, kind='event') == []:
        return None
    events = (
        db.query(Events2Posts)
        .filter(
            Events2Posts.status == 'ReadyToPost',
            Events2Posts.post_date.between(
                now - timedelta(minutes=5), now + timedelta(minutes=5)
            ),
        )
        .order_by(Events2Posts.queue)
        .all()
    )

    if not events:
        return None

    # Convert SQLAlchemy objects to Event objects
    result = [Event.from_database(event) for event in events
              if not has_source_conflict(event.score_breakdown)
              and (not require_prepared or event.is_ready or routing_locked(event.score_breakdown))
              and event.to_date and _as_utc(event.to_date) > now
              and event.from_date and (_as_utc(event.from_date) > now
                  or _as_utc(event.to_date) - _as_utc(event.from_date) >= timedelta(days=2))]

    return result or None


@db_session
def get_scrape_it_events(db) -> List[Event]:
    events = db.query(Events2Posts).filter(Events2Posts.status == 'Scrape').all()
    events = [Event.from_database(event) for event in events]

    return events


@db_session
def delete_scrape_rows(db, urls: list[str]):
    """Drop admin 'Scrape' placeholders once their URL has been processed."""
    db.query(Events2Posts).filter(
        Events2Posts.status == 'Scrape', Events2Posts.url.in_(urls)
    ).delete(synchronize_session=False)


@db_session
def delete_events2post_by_event_id(db, event_ids: list[str]):
    db.query(Events2Posts).filter(Events2Posts.event_id.in_(event_ids)).delete(
        synchronize_session=False
    )


@db_session
def update_approved_event(db, event_id: int, new_event_data: dict, *, verified_end=None):
    try:
        query = db.query(Events2Posts).filter(Events2Posts.id == event_id)
        if verified_end:
            # An older worker must not overwrite a newer source/slot or published event.
            query = query.filter(
                Events2Posts.url == verified_end['source'],
                Events2Posts.from_date == datetime.fromisoformat(verified_end['start']),
                Events2Posts.to_date == datetime.fromisoformat(verified_end['previous']),
                Events2Posts.status.in_(('ReadyToPost', 'OnlyApi')),
                func.nullif(Events2Posts.post_url, '').is_(None),
            ).with_for_update()
        event = query.one()
        if verified_end:
            incoming = parse_breakdown(new_event_data.get('score_breakdown')) or {}
            check = incoming.get('fact_check') or {}
            current = parse_breakdown(event.score_breakdown) or {}
            if check.get('status') != 'ok' or routing_locked(current) or current.get('publications'):
                return False
            event.to_date = datetime.fromisoformat(verified_end['end'])
            new_event_data = {**new_event_data, 'url': event.url, 'score_breakdown': {
                **incoming, 'fact_check': {**check, 'correction': verified_end},
            }}
        if 'score_breakdown' in new_event_data:
            incoming = parse_breakdown(new_event_data['score_breakdown']) or {}
            current = dict(parse_breakdown(event.score_breakdown) or {})
            # Preparation can update editorial data, never stale manual/publication metadata.
            for key in ('editorial', 'fact_check'):
                if isinstance(incoming.get(key), dict):
                    current[key] = incoming[key]
            new_event_data = {**new_event_data, 'score_breakdown': current}
        for key, value in new_event_data.items():
            if hasattr(event, key) and 'date' not in key:
                setattr(event, key, value)
        return True
    except exc.NoResultFound:
        return None


@db_session
def get_not_approved_events(db, params):
    query = db.query(EventsNotApproved)

    if params.ids:
        query = query.filter(EventsNotApproved.id.in_(params.ids))
    else:
        if params.date_from:
            query = query.filter(
                func.date(EventsNotApproved.explored_date) <= params.date_from.date()
            )
        if params.date_to:
            query = query.filter(
                func.date(EventsNotApproved.explored_date) <= params.date_to.date()
            )

        if params.limit:
            query = query.limit(params.limit)
            if params.page:
                query = query.offset(params.page * params.limit)

    events = query.all()
    result = [
        {
            field: getattr(event, field)
            for field in (params.fields or _default_event_fields(EventsNotApproved))
        }
        for event in events
    ]

    return result


@db_session
def update_not_approved_events_set_approved(db, event_ids=[]):
    db.query(EventsNotApproved).filter(EventsNotApproved.id.in_(event_ids)).update(
        {'approved': 1, 'status': 'approved'}
    )


@db_session
def update_expired_events(db, date):
    """Transition expired ReadyToPost events to a terminal status.

    - ``is_ready = True``  → ``'OnlyApi'`` — the event was prepared for publication
      but its date passed before it reached the channel. It was never actually
      posted, so it must not inflate the place's 'Posted' reputation (that used
      to create a feedback loop: daily series like «Большой стендап» piled up
      virtual Posted rows and pushed their venue to max reputation).
      'Posted' is now reserved for events that really went to the channel.
    - ``is_ready`` IS NULL / False → ``'Expired'`` — the event was never prepared
      by AI, nothing to post; kept as a separate status to avoid polluting
      the "published" analytics.
    """
    expired_filter = and_(
        Events2Posts.to_date < date,
        Events2Posts.status == 'ReadyToPost',
    )

    posted_count = (
        db.query(Events2Posts)
        .filter(expired_filter, Events2Posts.is_ready.is_(True))
        .update({'status': 'OnlyApi', 'post_date': None}, synchronize_session=False)
    )
    expired_count = (
        db.query(Events2Posts)
        .filter(
            expired_filter,
            or_(Events2Posts.is_ready.is_(False), Events2Posts.is_ready.is_(None)),
        )
        .update({'status': 'Expired', 'post_date': None}, synchronize_session=False)
    )

    return {'to_api': posted_count, 'expired': expired_count}


@db_session
def remove_old_not_approved_events(db, date):
    db.query(EventsNotApproved).filter(
        func.coalesce(EventsNotApproved.to_date, EventsNotApproved.from_date) < date
    ).delete(synchronize_session=False)


@db_session
def get_exhibitions(db):
    today = datetime.today()
    exhibitions = db.query(Exhibitions).filter(
        func.date(Exhibitions.date_before) >= today,
    )

    result = [
        {column.name: getattr(exhib, column.name) for column in exhib.__table__.columns}
        for exhib in exhibitions
    ]

    return result


@db_session
def create_event(db, event_data: dict, model):
    """
    Make new row in DB.

    Parameters
    ----------
    db : db
        DB session of SQLAlchemy .

    event_data : dict
        data for making row.

    model : class
        model SQLAlchemy.

    Returns
    -------
    object
        Maked object SQLAlchemy.
    """
    # Keep only keys that map to real columns — models differ (e.g. only
    # Events2Posts has main_category_id), so a shared event_dict may carry
    # fields the target model lacks.
    valid_columns = {col.name for col in model.__table__.columns}
    clean_data = {k: v for k, v in event_data.items() if k in valid_columns}
    event = model(**clean_data)
    db.add(event)
    db.commit()
    db.refresh(event)
    return {"id": event.id}  # or make Event model


@db_session
def add_events_to_post(
    db, events: List[Event], explored_date: datetime, queue_increase=2
):
    """
    Make new rows in table Events2Posts for posting.

    Parameters
    ----------
    events : List[Event]
        List of events for adding.

    explored_date : datetime
        Date of exploration.

    queue_increase : int
        Step of queue increase.

    Returns
    -------
    List[int]
        List of added events IDs.
    """
    from .helper.post_helper import PostHelper

    value = int(get_last_queue_value(db))

    def func(value=value, queue_increase=queue_increase):
        while True:
            value += queue_increase
            yield value

    queue_value_gen = func()

    # Load keywords once for the whole batch — avoids one DB query per event.
    place_index = _load_place_index(db)
    place_category_overrides = _load_place_category_overrides(db)
    scoring_cfg = getattr(settings, "scoring", {})
    window = scoring_cfg.get("repetition_window_days", 14)
    recent_titles = get_recent_event_titles(db, days=window)
    place_counts = get_place_post_counts(db)
    place_rep = get_place_reputation(
        db, auto_reject_threshold=_auto_reject_threshold(scoring_cfg)
    )
    place_cat_queue = get_place_category_queue_counts(db)
    date_counts = get_date_event_counts(
        db, days=scoring_cfg.get("date_scarcity_window_days", 10)
    )

    list_inserted_ids = []
    for event in events:

        event_dict = event.to_dict()
        event_dict.update(
            {
                'status': 'ReadyToPost',
                'queue': next(queue_value_gen),
                'explored_date': explored_date,
            }
        )

        if not event_dict.get('place_id'):
            event_dict['place_id'] = _match_place(
                place_index, event_dict.get('address'), event_dict.get('title')
            )

        _apply_place_category_override(event_dict, place_category_overrides)

        # Resolve main_category_id before scoring/dedup: approved-org events
        # arrive without it, and find_exhibition_duplicate only trusts
        # main_category_id — without this the exhibition check never fires here.
        main_category_id = resolve_main_category_id(
            db,
            category_str=event_dict.get('category'),
            current_main_category_id=event_dict.get('main_category_id'),
            title=event_dict.get('title', ''),
            full_text=event_dict.get('full_text', ''),
        )
        if main_category_id is not None:
            event_dict['main_category_id'] = main_category_id

        _apply_scoring(
            event_dict,
            event_dict.get('place_id'),
            recent_titles,
            place_counts,
            place_cat_queue,
            date_counts,
            place_reputation=place_rep,
        )

        dup_id = find_exhibition_duplicate(
            db=db,
            title=event_dict.get('title', ''),
            place_id=event_dict.get('place_id'),
            main_category_id=event_dict.get('main_category_id'),
        )
        if dup_id or find_run_parent(db=db, event=event_dict):
            continue

        place_view = _resolve_place_view(db, event_dict, place_index)
        if place_view:
            event_dict['place_id'] = place_view.id
        event_dict['prepared_text'] = event_dict.get('post')
        helper = PostHelper(event_dict, place=place_view)
        event_dict['post'] = helper.post_markdown()

        new_event = create_event(db, event_dict, Events2Posts)
        if new_event and 'id' in new_event:
            list_inserted_ids.append(new_event['id'])
            recent_titles.append(event_dict.get('title', ''))
            # Update in-memory counter so subsequent events in this batch feel the saturation
            pid = event_dict.get('place_id')
            cid = resolve_category_id(
                event_dict.get('main_category_id'),
                event_dict.get('category'),
                event_dict.get('title', ''),
                event_dict.get('full_text', ''),
            )
            if pid and cid is not None:
                key = (pid, cid)
                place_cat_queue[key] = place_cat_queue.get(key, 0) + 1

    return list_inserted_ids


@db_session
def add_events(
    db,
    events: List[Event],
    explored_date: datetime,
    table: str = "events_eventsnotapprovednew",
):
    """
    Add events to specified table.

    Parameters
    ----------
    events : List[Event]
        List of events for adding.

    explored_date : datetime
        Date of exploration.

    table : str
        Name of table for adding.

    Returns
    -------
    List[int]
        List of added events IDs.
    """
    model = MODEL_REGISTRY.get(table)
    if not model:
        raise ValueError(f"Unknown table: {table}")

    place_index = _load_place_index(db)
    place_category_overrides = _load_place_category_overrides(db)
    scoring_cfg = getattr(settings, "scoring", {})
    window = scoring_cfg.get("repetition_window_days", 14)
    recent_titles = get_recent_event_titles(db, days=window)
    place_counts = get_place_post_counts(db)
    place_rep = get_place_reputation(
        db, auto_reject_threshold=_auto_reject_threshold(scoring_cfg)
    )
    place_cat_queue = get_place_category_queue_counts(db)
    date_counts = get_date_event_counts(
        db, days=scoring_cfg.get("date_scarcity_window_days", 10)
    )

    list_inserted_ids = []
    for event in events:
        event_dict = event.to_dict()

        event_dict.update(
            {
                'approved': False,
                'explored_date': explored_date,
            }
        )

        # Place matching for EventsNotApproved
        if not event_dict.get('place_id'):
            event_dict['place_id'] = _match_place(
                place_index, event_dict.get('address'), event_dict.get('title')
            )

        _apply_place_category_override(event_dict, place_category_overrides)

        _apply_scoring(
            event_dict,
            event_dict.get('place_id'),
            recent_titles,
            place_counts,
            place_cat_queue,
            date_counts,
            place_reputation=place_rep,
        )

        try:
            new_event = create_event(db, event_dict, model)
        except (exc.DataError, exc.IntegrityError) as e:
            db.rollback()
            log.warning(
                f"Skip event {event_dict.get('event_id')!r} "
                f"({event_dict.get('source')}): {getattr(e, 'orig', e)}"
            )
            continue
        if new_event and 'id' in new_event:
            list_inserted_ids.append(new_event['id'])
            recent_titles.append(event_dict.get('title', ''))

    return list_inserted_ids


@db_session
def set_status(
    db: object, event_id: str, status: str, error_message: str = None
) -> None:
    """
    Update status of row in table Event2Post by event ID.

    Parameters
    ----------
    db : db
        DB session of SQLAlchemy.

    event_id : str
        Event ID.

    status : str
        New status for updating.

    error_message : str, optional
        Error details to store in score_breakdown['error'].
    """
    import json as _json

    event = db.query(Events2Posts).filter_by(event_id=event_id).first()
    if event:
        event.status = status
        if error_message:
            existing = {}
            if event.score_breakdown:
                try:
                    existing = (
                        _json.loads(event.score_breakdown)
                        if isinstance(event.score_breakdown, str)
                        else dict(event.score_breakdown)
                    )
                except Exception:
                    pass
            existing['error'] = {'message': error_message, 'status': status}
            event.score_breakdown = existing


@db_session
def set_post_url(
    db: object, event_id: str = None, post_url: str = None, row_id: int = None
) -> None:
    query = db.query(Events2Posts)
    event = (
        query.filter(Events2Posts.id == row_id).first()
        if row_id is not None
        else query.filter_by(event_id=event_id).first()
    )
    if event:
        event.post_url = post_url
        bd = dict(parse_breakdown(event.score_breakdown) or {})
        publications = list(bd.get('publications') or [])
        entry = {'kind': 'individual', 'url': post_url}
        if entry not in publications:
            publications.append(entry)
        bd['publications'] = publications
        event.score_breakdown = bd


@db_session
def claim_event_for_posting(
    db, event_id: int, allowed_statuses=("ReadyToPost",), claim_status="Publishing"
):
    """Atomically reserve an event for one Telegram send attempt."""
    event = (
        db.query(Events2Posts)
        .filter(Events2Posts.id == event_id)
        .with_for_update()
        .first()
    )
    if event is None:
        return {"reason": "not_found"}
    if event.post_url or event.status not in allowed_statuses:
        return {"reason": "already_claimed" if event.status == "Publishing" else "already_posted"}
    event.status = claim_status
    if claim_status == "Publishing":
        breakdown = dict(parse_breakdown(event.score_breakdown) or {})
        breakdown.pop("error", None)
        event.score_breakdown = breakdown or None
    db.flush()
    return {"reason": None, "event": Event.from_database(event)}


@db_session
def update_event_posting_state(
    db, row_id: int, status: str, error_message: str = None, post_date=None
):
    """Update posting state by primary key and clear any stale error on success."""
    event = db.query(Events2Posts).filter(Events2Posts.id == row_id).first()
    if event is None:
        return False
    event.status = status
    if post_date is not None:
        event.post_date = post_date
    breakdown = dict(parse_breakdown(event.score_breakdown) or {})
    if error_message:
        breakdown["error"] = {"message": error_message, "status": status}
    else:
        breakdown.pop("error", None)
    event.score_breakdown = breakdown or None
    return True


@db_session
def get_last_queue_value(db) -> int:
    result = (
        db.query(Events2Posts.queue)
        .filter_by(status='ReadyToPost')
        .order_by(Events2Posts.queue.desc())
        .first()
    )
    last_queue_value = result[0] if result and result[0] is not None else 0
    return last_queue_value


@db_session
def get_events_missing_images(db, event_ids: list = [], limit: int = 50) -> List[dict]:
    query = db.query(Events2Posts)

    if event_ids:
        query = query.filter(Events2Posts.id.in_(event_ids))
    else:
        query = query.filter(Events2Posts.status == 'ReadyToPost')

    query = query.filter(
        (Events2Posts.image_upload == None) | (Events2Posts.image_upload == ''),
        (Events2Posts.image != None) | (Events2Posts.image != ''),
    )

    if not limit:
        limit = 50

    events = query.limit(limit)

    events_wo_images = []
    for event in events:
        events_wo_images.append(
            {'id': event.id, 'event_id': event.event_id, 'image': event.image}
        )
    return events_wo_images


@db_session
def update_image_events(db, event_id: str, image_url: str, s3_key: str = None) -> None:
    update_fields = {"image": image_url}
    if s3_key:
        update_fields["image_upload"] = s3_key
    db.query(Events2Posts).filter_by(id=event_id).update(update_fields)


@db_session
def save_api_request_log(db, request_info: dict):
    api_request_log = ApiRequestLog(**request_info)
    db.add(api_request_log)


######## DSN BOT ########
####––––––START––––––####


@db_session
def add_posted_event_to_dsn_bot(db, event, post_id):
    event_data = {
        "id": event.event_id,
        "title": event.title,
        "post_id": post_id,
        "date_from": event.from_date,
        "date_to": event.to_date,
        "price": event.price,
    }

    event = DsnBotEvents(**event_data)
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


@db_session
def add_exhibition_to_dsn_bot(db, event, post_id):
    event_data = {
        "title": event.title,
        "post_id": post_id,
        "date_before": event.to_date,
        "price": event.price,
    }
    db.add(Exhibitions(**event_data))


@db_session
def remove_event_from_dsn_bot(db, date):
    db.query(DsnBotEvents).filter(DsnBotEvents.date_to < date).delete(
        synchronize_session=False
    )


@db_session
def get_pending_reminders(db):
    """Due reminders of saved events (dsn_user_event, written by DavaiSNami_bot)."""
    now = datetime.now(timezone.utc)
    query = (
        db.query(DsnUserEvent)
        .join(Events2Posts, Events2Posts.id == DsnUserEvent.event_id)
        .options(joinedload(DsnUserEvent.user), joinedload(DsnUserEvent.event))
        .filter(
            DsnUserEvent.remind_datetime != None,
            DsnUserEvent.remind_datetime <= now,
            DsnUserEvent.remind_datetime >= now - timedelta(minutes=60),
            # The bot saves favourites with remind_sent NULL.
            DsnUserEvent.remind_sent.isnot(True),
        )
        .order_by(DsnUserEvent.id)
    )

    reminders = []
    for remind_event in query.all():
        event = remind_event.event
        reminders.append(
            {
                'id': remind_event.id,
                'telegram_id': (
                    remind_event.user.telegram_id if remind_event.user else None
                ),
                'event_id': event.id if event else None,
                'post_url': event.post_url if event else None,
                'title': event.title if event else None,
                'price': event.price if event else None,
                'from_date': event.from_date if event else None,
                'remind_datetime': remind_event.remind_datetime,
            }
        )
    return reminders


@db_session
def mark_reminder_sent(db, reminder_id: int):
    remind_event = db.get(DsnUserEvent, reminder_id)
    if remind_event:
        remind_event.remind_sent = True
        db.commit()


####––––––FINISH––––––####


### Scoring helpers ###
######–--START--–######


#: Statuses under which an exhibition counts as already known.
EXHIBITION_KNOWN_STATUSES = ('Posted', 'ReadyToPost', 'OnlyApi', 'Spam', 'Duplicate')


def is_same_run(dup: dict, main_category_id) -> bool:
    """True when an embedding neighbour is the same run, not a re-run."""
    if dup.get('dates_overlap'):
        return True
    return main_category_id == 11 and dup.get('main_category_id') == 11


#: Shortest event that counts as a run absorbing its day tickets.
RUN_MIN_DAYS = 2
RUN_FIELDS = ('title', 'url', 'ticket_url', 'place_id', 'from_date', 'to_date')


def _as_utc(value):
    """Aware UTC datetime; naive values are taken as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_inside_run(from_date, to_date, run_from, run_to) -> bool:
    """True when a shorter event starts within a run of at least RUN_MIN_DAYS."""
    from_date, to_date = _as_utc(from_date), _as_utc(to_date)
    run_from, run_to = _as_utc(run_from), _as_utc(run_to)
    if from_date is None or run_from is None or run_to is None:
        return False
    run_length = run_to - run_from
    if run_length < timedelta(days=RUN_MIN_DAYS):
        return False
    length = (to_date or from_date) - from_date
    return length < run_length and run_from - timedelta(days=1) <= from_date <= run_to


@db_session
def find_run_parent(
    db,
    event: dict,
    embedding=None,
    embedding_model: str = None,
    exclude_id: int = None,
    threshold: float = 0.8,
    max_distance: float = 0.08,
    lookup_days: int = 180,
) -> int:
    """Id of the same organizer's multi-day run this day ticket belongs to, else 0.

    Matches by title core or, when the run's title was edited, by embedding.
    """
    org = organizer_key(event.get('url'), event.get('ticket_url'), event.get('place_id'))
    from_date = _as_utc(event.get('from_date'))
    to_date = _as_utc(event.get('to_date'))
    if org is None or from_date is None:
        return 0

    columns = [Events2Posts.id] + [getattr(Events2Posts, f) for f in RUN_FIELDS]
    use_embedding = embedding is not None and bool(embedding_model)
    if use_embedding:
        columns += [
            Events2Posts.embedding_model,
            Events2Posts.embedding.cosine_distance(embedding).label('distance'),
        ]
    if org.startswith('place:'):
        org_filter = Events2Posts.place_id == event.get('place_id')
    else:
        org_filter = or_(
            Events2Posts.url.ilike(f'%://{org}.%'),
            Events2Posts.ticket_url.ilike(f'%://{org}.%'),
        )
    query = db.query(*columns).filter(
        org_filter,
        Events2Posts.status.in_(('Posted', 'ReadyToPost', 'OnlyApi')),
        Events2Posts.from_date <= from_date + timedelta(days=1),
        Events2Posts.to_date >= from_date,
        Events2Posts.explored_date >= datetime.now(timezone.utc) - timedelta(days=lookup_days),
    )
    if exclude_id:
        query = query.filter(Events2Posts.id != exclude_id)

    for row in query.all():
        if organizer_key(row.url, row.ticket_url, row.place_id) != org:
            continue
        if not is_inside_run(from_date, to_date, row.from_date, row.to_date):
            continue
        if title_containment(event.get('title'), row.title) > threshold:
            return row.id
        if (
            use_embedding
            and row.embedding_model == embedding_model
            and row.distance is not None
            and row.distance <= max_distance
        ):
            return row.id
    return 0


@db_session
def find_exhibition_duplicate(
    db,
    title: str,
    place_id: int,
    main_category_id: int,
    lookup_days: int = 180,
    threshold: float = 0.8,
) -> int:
    """Returns Events2Posts.id of an existing exhibition (category=11) at the same place
    with the same title core (containment > threshold) seen within `lookup_days`. 0 if no dup.

    Timepad re-publishes the same exhibition with new dates; this helper catches such
    duplicates by place + title core so we don't post the same thing repeatedly.
    Uses normalized containment (not Jaccard): stored titles carry AI-added emoji
    and scraper boilerplate ("Входной билет на ..."), which dilute Jaccard below
    any usable threshold even for identical exhibitions.
    """
    from .scoring import _is_exhibition_by_id, title_containment

    if not _is_exhibition_by_id(main_category_id):
        return 0
    if not title or not place_id:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=lookup_days)
    candidates = (
        db.query(Events2Posts.id, Events2Posts.title)
        .filter(
            Events2Posts.main_category_id == 11,
            Events2Posts.place_id == place_id,
            Events2Posts.status.in_(EXHIBITION_KNOWN_STATUSES),
            Events2Posts.explored_date >= cutoff,
        )
        .all()
    )
    for existing_id, existing_title in candidates:
        if existing_title and title_containment(title, existing_title) > threshold:
            return existing_id
    return 0


@db_session
def compute_taste_score(
    db,
    embedding,
    embedding_model: str,
    k: int = 10,
    max_distance: float = 0.3,
    min_neighbors: int = 3,
) -> Optional[int]:
    """kNN "taste" component: how similar is this event to what we really post?

    Looks at the k nearest labeled events (same embedding model) within
    max_distance: really-posted (Posted with post_url) count as positive,
    manually killed (Spam) as negative. Raw TG source messages are excluded,
    including legacy rows in Events2Posts. Returns a 0-100 score from the
    distance-weighted positive share.

    Returns None when there's no embedding or fewer than min_neighbors close
    labeled events — a NOVEL event gets no taste component (and no penalty),
    it is scored by the base formula alone. Evidence moves the score, absence
    of evidence doesn't.
    """
    if embedding is None or not embedding_model:
        return None

    distance = Events2Posts.embedding.cosine_distance(embedding).label('distance')
    is_posted = and_(
        Events2Posts.status == 'Posted',
        Events2Posts.post_url.isnot(None),
        Events2Posts.post_url != '',
    )
    rows = (
        db.query(Events2Posts.status, distance)
        .filter(
            Events2Posts.embedding.isnot(None),
            Events2Posts.embedding_model == embedding_model,
            Events2Posts.source.is_distinct_from("TG"),
            or_(is_posted, Events2Posts.status == 'Spam'),
        )
        .order_by(distance)
        .limit(k)
        # Taste is the shared "vibe": every city's posts and spam teach it, so
        # a new city starts with the channel's judgement instead of none.
        # scoring.taste_scope="city" limits it to the current city's history.
        .execution_options(all_cities=_taste_is_shared())
        .all()
    )

    neighbors = [
        (status, dist)
        for status, dist in rows
        if dist is not None and dist <= max_distance
    ]
    if len(neighbors) < min_neighbors:
        return None

    # Closer neighbours weigh more; at max_distance the weight reaches 0.
    weighted_pos = 0.0
    weight_sum = 0.0
    for status, dist in neighbors:
        weight = 1.0 - (dist / max_distance)
        weight_sum += weight
        if status == 'Posted':
            weighted_pos += weight
    if weight_sum <= 0:
        return None
    return int(round(100 * weighted_pos / weight_sum))


@db_session
def apply_taste_to_promote_candidates(
    db,
    pool_min_score: int = 60,
    limit: int = 200,
) -> dict:
    """Recompute NotApproved candidate scores with the kNN taste component.

    Runs right before auto-promotion (after candidates got embeddings):
    good-taste events just below the promote threshold are rescued, bad-taste
    ones above it are demoted — both BEFORE the threshold selection.

    Idempotent: the base components stay as stored, taste is recomputed fresh
    and the total is rebuilt from scratch each run.
    """
    from .scoring import apply_taste_to_breakdown

    scoring_cfg = getattr(settings, "scoring", {}) or {}
    k = scoring_cfg.get("taste_k", 10)
    max_distance = scoring_cfg.get("taste_max_neighbor_distance", 0.3)
    min_neighbors = scoring_cfg.get("taste_min_neighbors", 3)

    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
    candidates = (
        db.query(EventsNotApproved)
        .filter(
            EventsNotApproved.status.in_(['new', 'extracted']),
            EventsNotApproved.source != 'TG',
            EventsNotApproved.from_date > msk_now,
            EventsNotApproved.score >= pool_min_score,
            EventsNotApproved.embedding.isnot(None),
            EventsNotApproved.score_breakdown.isnot(None),
        )
        .order_by(EventsNotApproved.score.desc())
        .limit(limit)
        .all()
    )

    updated, novel, score_ups, score_downs = 0, 0, 0, 0
    for event in candidates:
        taste = compute_taste_score(
            db=db,
            embedding=event.embedding,
            embedding_model=event.embedding_model,
            k=k,
            max_distance=max_distance,
            min_neighbors=min_neighbors,
        )
        if taste is None:
            novel += 1
            continue
        breakdown = apply_taste_to_breakdown(event.score_breakdown, taste, scoring_cfg)
        if breakdown is None:
            continue
        new_total = breakdown["total"]
        if event.score is not None:
            if new_total > event.score:
                score_ups += 1
            elif new_total < event.score:
                score_downs += 1
        event.score = new_total
        event.score_breakdown = breakdown
        updated += 1

    if updated:
        db.commit()

    return {
        'candidates': len(candidates),
        'updated': updated,
        'novel_skipped': novel,
        'score_ups': score_ups,
        'score_downs': score_downs,
    }


def _dates_overlap(a_from, a_to, b_from, b_to) -> bool:
    """True when [a_from, a_to] and [b_from, b_to] intersect (missing to == from)."""
    if a_from is None or b_from is None:
        return False
    a_end = a_to or a_from
    b_end = b_to or b_from
    return a_from <= b_end and b_from <= a_end


@db_session
def find_embedding_duplicate(
    db,
    embedding,
    embedding_model: str,
    from_date=None,
    to_date=None,
    exclude_id: int = None,
    max_distance: float = 0.08,
    lookup_days: int = 180,
) -> Optional[dict]:
    """Closest visible Events2Posts event by embedding, if within max_distance.

    Compares only vectors of the same embedding_model against Posted /
    ReadyToPost / OnlyApi events explored within lookup_days. Returns
    {id, title, status, distance, dates_overlap} or None.

    dates_overlap distinguishes a true duplicate (same run of the same event,
    date ranges intersect) from a re-run/series instance (same event on new
    dates — should not go to the channel again, but is fine for the API).
    """
    if embedding is None or not embedding_model:
        return None

    cutoff = datetime.now(timezone.utc) - timedelta(days=lookup_days)
    distance = Events2Posts.embedding.cosine_distance(embedding).label('distance')
    query = db.query(
        Events2Posts.id,
        Events2Posts.title,
        Events2Posts.status,
        Events2Posts.from_date,
        Events2Posts.to_date,
        Events2Posts.main_category_id,
        distance,
    ).filter(
        Events2Posts.embedding.isnot(None),
        Events2Posts.embedding_model == embedding_model,
        Events2Posts.status.in_(('Posted', 'ReadyToPost', 'OnlyApi')),
        Events2Posts.explored_date >= cutoff,
    )
    if exclude_id:
        query = query.filter(Events2Posts.id != exclude_id)

    row = query.order_by(distance).first()
    if row is None or row.distance is None or row.distance > max_distance:
        return None

    return {
        'id': row.id,
        'title': row.title,
        'status': row.status,
        'distance': float(row.distance),
        'dates_overlap': _dates_overlap(from_date, to_date, row.from_date, row.to_date),
        'main_category_id': row.main_category_id,
    }


def _enrich_event_from_duplicate(db, target_id: int, source_data: dict) -> List[str]:
    """Fill empty fields of the surviving event from a discarded duplicate.

    Only empty fields are filled — the survivor's own data always wins.
    Returns the list of updated field names.
    """
    target = db.query(Events2Posts).get(target_id)
    if target is None:
        return []
    updated = []
    for field in ('image', 'ticket_url', 'url', 'price', 'price_int', 'full_text'):
        new_value = source_data.get(field)
        if new_value in (None, ''):
            continue
        if getattr(target, field, None) in (None, ''):
            setattr(target, field, new_value)
            updated.append(field)
    return updated


@db_session
def dedupe_ready_queue(
    db,
    max_distance: float = 0.08,
    lookup_days: int = 180,
    dry_run: bool = False,
) -> dict:
    """Sweep the ReadyToPost queue for embedding near-duplicates.

    For every ReadyToPost event with an embedding, find its closest neighbour
    (Posted/OnlyApi/ReadyToPost, same embedding model). When distance <= max_distance:

      - neighbour is Posted/OnlyApi, dates overlap → 'Duplicate' (same run,
        already covered elsewhere; invisible everywhere, neutral for reputation)
      - neighbour is Posted/OnlyApi, no overlap → 'OnlyApi' (a re-run of the
        same event/series: keep off the channel, still served by the API)
      - both ReadyToPost, dates overlap → keep the better one (prepared first,
        then higher score, then earlier queue), demote the other to 'Duplicate'
      - both ReadyToPost, no overlap → earlier from_date keeps the channel slot,
        the later instance goes to 'OnlyApi'

    Before that, a day ticket inside the same organizer's multi-day run
    (find_run_parent) goes to 'Duplicate' regardless of embedding.

    Catches duplicates from every inflow (auto-promote, approved orgs, manual
    API adds). Run after embeddings are refreshed. dry_run=True only reports.
    """
    ready_events = (
        db.query(Events2Posts)
        .filter(Events2Posts.status == 'ReadyToPost')
        .order_by(Events2Posts.queue.asc().nullslast(), Events2Posts.id.asc())
        .all()
    )

    def _rank(event):
        # Higher tuple wins the channel slot.
        return (
            bool(event.is_ready),
            event.score or -1,
            -(event.queue if event.queue is not None else 10**9),
            -event.id,
        )

    decided = {}  # id → (new_status, dup_of_id, distance)
    for event in ready_events:
        if event.id in decided or routing_locked(event.score_breakdown):
            continue
        parent_id = find_run_parent(
            db=db,
            event={f: getattr(event, f) for f in RUN_FIELDS},
            embedding=event.embedding,
            embedding_model=event.embedding_model,
            exclude_id=event.id,
            max_distance=max_distance,
            lookup_days=lookup_days,
        )
        if parent_id and parent_id not in decided:
            decided[event.id] = ('Duplicate', parent_id, None)
            if not dry_run:
                _enrich_event_from_duplicate(db, parent_id, orm_to_dict(event))
                event.status = 'Duplicate'
                event.post_date = None
            continue
        if event.embedding is None:
            continue
        dup = find_embedding_duplicate(
            db=db,
            embedding=event.embedding,
            embedding_model=event.embedding_model,
            from_date=event.from_date,
            to_date=event.to_date,
            exclude_id=event.id,
            max_distance=max_distance,
            lookup_days=lookup_days,
        )
        if dup is None or dup['id'] in decided:
            continue

        same_run = is_same_run(dup, event.main_category_id)
        if dup['status'] in ('Posted', 'OnlyApi'):
            loser, new_status = event, ('Duplicate' if same_run else 'OnlyApi')
            keeper_id = dup['id']
        else:  # both ReadyToPost
            other = db.query(Events2Posts).get(dup['id'])
            if other is None:
                continue
            if same_run:
                loser = other if _rank(event) >= _rank(other) else event
                new_status = 'Duplicate'
            else:
                # Same series on different dates: earlier one keeps the channel.
                if event.from_date is None:
                    loser = event
                elif other.from_date is None:
                    loser = other
                else:
                    loser = other if event.from_date <= other.from_date else event
                new_status = 'OnlyApi'
            keeper_id = event.id if loser.id != event.id else dup['id']

        if routing_locked(loser.score_breakdown):
            continue
        decided[loser.id] = (new_status, keeper_id, dup['distance'])
        if not dry_run:
            if new_status == 'Duplicate':
                _enrich_event_from_duplicate(db, keeper_id, orm_to_dict(loser))
            bd = dict(parse_breakdown(loser.score_breakdown) or {})
            bd['routing'] = {'reason': 'repeat' if new_status == 'OnlyApi' else 'duplicate'}
            loser.score_breakdown = bd
            loser.status = new_status
            loser.post_date = None

    if not dry_run and decided:
        db.commit()

    return {
        'checked': len(ready_events),
        'dry_run': dry_run,
        'decisions': [
            {
                'id': event_id,
                'new_status': new_status,
                'duplicate_of': keeper_id,
                'distance': round(distance, 4) if distance is not None else None,
            }
            for event_id, (new_status, keeper_id, distance) in decided.items()
        ],
    }


@db_session
def mark_events_as_digested(db, event_ids: list, post_url: str = None) -> dict:
    """Take digested events off the channel queue: ReadyToPost -> OnlyApi.
    """
    if not event_ids:
        return {"moved": 0, "skipped": 0}

    rows = (
        db.query(Events2Posts)
        .filter(Events2Posts.id.in_(list(event_ids)))
        .all()
    )
    moved = 0
    for event in rows:
        bd = dict(parse_breakdown(event.score_breakdown) or {})
        publications = list(bd.get('publications') or [])
        if event.status == 'Posted' and not publications:
            publications.append({'kind': 'legacy_unknown', 'url': event.post_url})
        entry = {'kind': 'digest', 'url': post_url}
        if entry not in publications:
            publications.append(entry)
        bd['publications'] = publications
        event.score_breakdown = bd
        if event.status != 'ReadyToPost' or routing_locked(bd):
            continue
        event.status = 'OnlyApi'
        if post_url:
            event.post_url = post_url
        moved += 1
    db.commit()
    return {"moved": moved, "skipped": len(rows) - moved}


def _recent_titles_keyed(db, days: int = 14) -> List[tuple]:
    """Return (table, id, title) from both tables for the last N days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = []
    for model in (Events2Posts, EventsNotApproved):
        rows += [
            (model.__tablename__, row_id, title)
            for row_id, title in db.query(model.id, model.title)
            .filter(model.explored_date >= cutoff)
            .all()
            if title
        ]
    return rows


def _titles_except(rows: List[tuple], table: str, event_id: int) -> List[str]:
    """Titles for the repetition check without the event's own row."""
    return [title for t, i, title in rows if (t, i) != (table, event_id)]


def get_recent_event_titles(db, days: int = 14) -> List[str]:
    """Return titles from both tables for the last N days (repetition check)."""
    return [title for _, _, title in _recent_titles_keyed(db, days)]


@db_session
def get_place_post_counts(db) -> dict:
    """Return {place_id: count} of Posted events per place (for reputation)."""
    rows = (
        db.query(Events2Posts.place_id, func.count(Events2Posts.id))
        .filter(
            Events2Posts.place_id.isnot(None),
            Events2Posts.status == "Posted",
        )
        .group_by(Events2Posts.place_id)
        .all()
    )
    return {place_id: cnt for place_id, cnt in rows}


@db_session
def get_place_reputation(db, auto_reject_threshold: int = 39) -> dict:
    """Return {place_id: {posted, ready, onlyapi, rejected, spam}} for place reputation.

    Positive signals (Events2Posts): Posted, ReadyToPost, OnlyApi.
    Negative signals:
      - Events2Posts: Rejected (AI/manual), Spam (manual from UI).
      - EventsNotApproved: spam (any score) and rejected with score > auto_reject_threshold.
        Low-score auto-rejections (score <= threshold, set by auto_reject_low_score_events)
        are excluded — they carry no information beyond the score itself and would create
        a feedback loop that keeps lowering a place's reputation. 'duplicate' is also
        excluded: it reflects title repetition, not venue quality.

    Weights are applied later in scoring._score_place.
    """
    reputation = {}

    def _bucket(place_id):
        return reputation.setdefault(
            place_id,
            {"posted": 0, "ready": 0, "onlyapi": 0, "rejected": 0, "spam": 0},
        )

    e2p_status_to_key = {
        "Posted": "posted",
        "ReadyToPost": "ready",
        "OnlyApi": "onlyapi",
        "Rejected": "rejected",
        "Spam": "spam",
    }
    e2p_rows = (
        db.query(Events2Posts.place_id, Events2Posts.status, func.count(Events2Posts.id))
        .filter(
            Events2Posts.place_id.isnot(None),
            Events2Posts.status.in_(tuple(e2p_status_to_key.keys())),
        )
        .group_by(Events2Posts.place_id, Events2Posts.status)
        .all()
    )
    for place_id, status, cnt in e2p_rows:
        _bucket(place_id)[e2p_status_to_key[status]] += cnt

    # EventsNotApproved: spam (any score) + informed rejected (score above auto threshold).
    na_rows = (
        db.query(
            EventsNotApproved.place_id,
            EventsNotApproved.status,
            func.count(EventsNotApproved.id),
        )
        .filter(
            EventsNotApproved.place_id.isnot(None),
            or_(
                EventsNotApproved.status == "spam",
                and_(
                    EventsNotApproved.status == "rejected",
                    EventsNotApproved.score > auto_reject_threshold,
                ),
            ),
        )
        .group_by(EventsNotApproved.place_id, EventsNotApproved.status)
        .all()
    )
    for place_id, status, cnt in na_rows:
        key = "spam" if status == "spam" else "rejected"
        _bucket(place_id)[key] += cnt

    return reputation


@db_session
def get_date_event_counts(db, days: int = 10) -> dict:
    """Return {date: count} of events per from_date within the next N days.

    Counts Events2Posts (Posted/ReadyToPost) + EventsNotApproved (all statuses).
    The combined count tells us whether the system has data for that date at all
    (used to avoid boosting events for dates that simply haven't been scraped yet).
    """
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = today + timedelta(days=days)

    rows_e2p = (
        db.query(Events2Posts.from_date)
        .filter(
            Events2Posts.from_date >= today,
            Events2Posts.from_date < cutoff,
            Events2Posts.status.in_(["Posted", "ReadyToPost", "Expired", "OnlyApi"]),
        )
        .all()
    )
    rows_na = (
        db.query(EventsNotApproved.from_date)
        .filter(
            EventsNotApproved.from_date >= today,
            EventsNotApproved.from_date < cutoff,
        )
        .all()
    )

    counts = {}
    for (dt,) in rows_e2p + rows_na:
        if dt:
            d = dt.date() if hasattr(dt, "date") else dt
            counts[d] = counts.get(d, 0) + 1
    return counts


@db_session
def get_place_category_queue_counts(db) -> dict:
    """Return {(place_id, category_id): count} of ReadyToPost events per place+category.

    Used to detect venue/genre saturation in the posting queue.
    """
    rows = (
        db.query(
            Events2Posts.place_id,
            Events2Posts.main_category_id,
            func.count(Events2Posts.id),
        )
        .filter(
            Events2Posts.place_id.isnot(None),
            Events2Posts.main_category_id.isnot(None),
            Events2Posts.status == "ReadyToPost",
        )
        .group_by(Events2Posts.place_id, Events2Posts.main_category_id)
        .all()
    )
    return {(place_id, cat_id): cnt for place_id, cat_id, cnt in rows}


def _get_scoring_config() -> dict:
    """Return scoring config merged with adaptive overrides from Redis."""
    base = getattr(settings, "scoring", {})
    try:
        from .celery_app import redis_client

        adaptive = load_from_redis(redis_client)
        return merge_adaptive_config(base, adaptive)
    except Exception:
        return base


def _auto_reject_threshold(scoring_cfg: dict) -> int:
    """Score at/below which events are auto-rejected (excluded from negative reputation).

    Mirrors auto_reject_low_score_events (max_score=39). Configurable via
    scoring.place_reputation.auto_reject_threshold.
    """
    return (scoring_cfg.get("place_reputation", {}) or {}).get(
        "auto_reject_threshold", 39
    )


def _apply_scoring(
    event_dict: dict,
    place_id,
    recent_titles: List[str],
    place_post_counts: dict,
    place_category_queue_counts: dict = None,
    date_event_counts: dict = None,
    place_reputation: dict = None,
):
    """Calculate score and write score/score_breakdown into event_dict."""
    scoring_config = _get_scoring_config()
    breakdown = calculate_score(
        event_data=event_dict,
        existing_titles=recent_titles,
        place_id=place_id,
        scoring_config=scoring_config,
        place_post_counts=place_post_counts,
        place_category_queue_counts=place_category_queue_counts,
        date_event_counts=date_event_counts,
        place_reputation=place_reputation,
    )
    event_dict["score"] = breakdown.total
    event_dict["score_breakdown"] = breakdown.to_dict()


class _LazyScoring:
    """Score event dicts that arrive without one; loads the scoring context once."""

    def __init__(self, db, *, exclude_not_approved_id=None):
        self.db = db
        self.exclude_not_approved_id = exclude_not_approved_id
        self.ctx = None

    def apply(self, event_dict: dict):
        if event_dict.get("score") is not None:
            return
        if self.ctx is None:
            cfg = getattr(settings, "scoring", {})
            self.ctx = dict(
                recent_titles=_titles_except(
                    _recent_titles_keyed(self.db, days=cfg.get("repetition_window_days", 14)),
                    EventsNotApproved.__tablename__,
                    self.exclude_not_approved_id,
                ),
                place_counts=get_place_post_counts(self.db),
                place_cat_queue=get_place_category_queue_counts(self.db),
                date_counts=get_date_event_counts(
                    self.db, days=cfg.get("date_scarcity_window_days", 10)
                ),
                place_rep=get_place_reputation(
                    self.db, auto_reject_threshold=_auto_reject_threshold(cfg)
                ),
            )
        c = self.ctx
        _apply_scoring(
            event_dict,
            event_dict.get("place_id"),
            c["recent_titles"],
            c["place_counts"],
            c["place_cat_queue"],
            c["date_counts"],
            place_reputation=c["place_rep"],
        )
        c["recent_titles"].append(event_dict.get("title", ""))


@db_session
def recalculate_event_score(
    db, event_id: int, table: str = "events_events2post"
) -> dict:
    """Recalculate score for a single event (after AI fills place/category).

    Returns
    -------
    dict
        {"score": int, "score_breakdown": str} or None.
    """
    model = MODEL_REGISTRY.get(table)
    if not model:
        return None

    event = db.query(model).filter_by(id=event_id).first()
    if not event:
        return None

    event_dict = {col.name: getattr(event, col.name) for col in event.__table__.columns}

    scoring_config = _get_scoring_config()
    window = scoring_config.get("repetition_window_days", 14)
    recent_titles = _titles_except(
        _recent_titles_keyed(db, days=window), table, event_id
    )
    place_counts = get_place_post_counts(db)
    place_rep = get_place_reputation(
        db, auto_reject_threshold=_auto_reject_threshold(scoring_config)
    )
    place_cat_queue = get_place_category_queue_counts(db)
    date_counts = get_date_event_counts(
        db, days=scoring_config.get("date_scarcity_window_days", 10)
    )

    breakdown = calculate_score(
        event_data=event_dict,
        taste_score=(parse_breakdown(event_dict.get("score_breakdown")) or {}).get("taste"),
        existing_titles=recent_titles,
        place_id=event_dict.get("place_id"),
        scoring_config=scoring_config,
        place_post_counts=place_counts,
        place_category_queue_counts=place_cat_queue,
        date_event_counts=date_counts,
        place_reputation=place_rep,
    )

    event.score = breakdown.total
    event.score_breakdown = breakdown.to_dict()
    db.commit()

    return {"score": breakdown.total, "score_breakdown": breakdown.to_json()}


@db_session
def recalculate_scores_bulk(
    db,
    table: str = "events_eventsnotapprovednew",
    ids: list[int] = None,
    only_null: bool = True,
) -> dict:
    """Resolve place_id (if missing) and recalculate score for a batch of events.

    Parameters
    ----------
    table : str
        "events_events2post" or "events_eventsnotapprovednew"
    ids : list[int] | None
        If given — process only these IDs; otherwise process all matching the filter.
    only_null : bool
        If True — skip events that already have a score (score IS NOT NULL).

    Returns
    -------
    dict
        {"updated": int, "skipped": int}
    """
    model = MODEL_REGISTRY.get(table)
    if not model:
        return {"error": f"Unknown table: {table}", "updated": 0, "skipped": 0}

    query = db.query(model)
    if ids:
        query = query.filter(model.id.in_(ids))
    if only_null:
        query = query.filter(model.score.is_(None))

    events = query.all()
    if not events:
        return {"updated": 0, "skipped": 0}

    place_index = _load_place_index(db)
    scoring_config = _get_scoring_config()
    window = scoring_config.get("repetition_window_days", 14)
    recent_rows = _recent_titles_keyed(db, days=window)
    place_counts = get_place_post_counts(db)
    place_rep = get_place_reputation(
        db, auto_reject_threshold=_auto_reject_threshold(scoring_config)
    )
    place_cat_queue = get_place_category_queue_counts(db)
    date_counts = get_date_event_counts(
        db, days=scoring_config.get("date_scarcity_window_days", 10)
    )

    updated = 0
    skipped = 0
    for event in events:
        try:
            # Resolve place_id if missing
            if not event.place_id:
                event.place_id = _match_place(
                    place_index,
                    getattr(event, "address", None),
                    getattr(event, "title", None),
                )

            event_dict = {
                col.name: getattr(event, col.name) for col in event.__table__.columns
            }
            breakdown = calculate_score(
                event_data=event_dict,
                taste_score=(parse_breakdown(event.score_breakdown) or {}).get("taste"),
                existing_titles=_titles_except(recent_rows, table, event.id),
                place_id=event.place_id,
                scoring_config=scoring_config,
                place_post_counts=place_counts,
                place_category_queue_counts=place_cat_queue,
                date_event_counts=date_counts,
                place_reputation=place_rep,
            )

            event.score = breakdown.total
            event.score_breakdown = breakdown.to_dict()
            updated += 1
        except Exception:
            skipped += 1

    db.commit()
    return {"updated": updated, "skipped": skipped}


@db_session
def reject_event_by_ai(db, event_id: int, reason: str = None):
    """Mark an Events2Posts event as rejected by AI during prepare step.

    Stores the rejection reason in score_breakdown JSONB and sets status to 'rejected'.
    """
    import json as _json

    event = db.query(Events2Posts).filter_by(id=event_id).first()
    if not event or routing_locked(event.score_breakdown):
        return False

    # Merge ai_review into existing score_breakdown
    existing = {}
    if event.score_breakdown:
        try:
            existing = (
                _json.loads(event.score_breakdown)
                if isinstance(event.score_breakdown, str)
                else dict(event.score_breakdown)
            )
        except Exception:
            pass
    existing['ai_review'] = {'relevant': False, 'reason': reason or ''}
    event.score_breakdown = existing
    event.status = 'Rejected'
    event.is_ready = False
    db.commit()
    return True


@db_session
def get_adaptive_scoring_data(db, days: int = 30) -> dict:
    """Collect positive and negative events for adaptive scoring.

    Positive: Events2Posts (except legacy raw TG source messages).
    Negative: EventsNotApproved with rejected/spam/not_event/duplicate status,
              or 'new' older than 7 days (ignored), except Telegram candidates.
    Raw Telegram source messages (TG) are an extraction inbox, not events.

    Returns {"positive": [dict], "negative": [dict]}
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    stale_cutoff = datetime.now(timezone.utc) - timedelta(days=7)

    # Positive: events created in the window, excluding legacy raw TG messages.
    pos_query = db.query(Events2Posts).filter(
        Events2Posts.explored_date >= cutoff,
        Events2Posts.source.is_distinct_from("TG"),
    )
    positive = []
    for e in pos_query:
        positive.append({col.name: getattr(e, col.name) for col in e.__table__.columns})

    # TG is the raw source message, while telegram is an extracted event.
    # A non-event source message or an untouched manual-review candidate is
    # not evidence that the Telegram event source is poor.
    neg_query = db.query(EventsNotApproved).filter(
        EventsNotApproved.explored_date >= cutoff,
        EventsNotApproved.source.is_distinct_from("TG"),
        or_(
            EventsNotApproved.status.in_(["rejected", "not_event", "spam", "duplicate"]),
            and_(
                EventsNotApproved.status == "new",
                EventsNotApproved.explored_date < stale_cutoff,
                EventsNotApproved.source.is_distinct_from("telegram"),
            ),
        ),
    )
    negative = []
    for e in neg_query:
        negative.append({col.name: getattr(e, col.name) for col in e.__table__.columns})

    return {"positive": positive, "negative": negative}


######–--FINISH--–######


### Place lookup ###
######–-START-–######

_MIN_KEYWORD_LENGTH = 4


def _load_place_keywords(db) -> list[tuple[str, int]]:
    """Load all usable PlaceKeywords from DB, sorted longest-first.

    Returns list of (keyword_lower, place_id) tuples ready for Python matching.
    Helper — always called with db from outer @db_session function.
    """
    # PlaceKeyword has no city of its own: the join puts the city filter of
    # Place on it, so a Kazan event never matches an SPb venue's keyword.
    rows = (
        db.query(PlaceKeyword.place_keyword, PlaceKeyword.place_id)
        .join(Place, Place.id == PlaceKeyword.place_id)
        .filter(func.length(PlaceKeyword.place_keyword) >= _MIN_KEYWORD_LENGTH)
        .order_by(func.length(PlaceKeyword.place_keyword).desc())
        .all()
    )
    return [(kw.lower(), place_id) for kw, place_id in rows]


def _load_place_index(db) -> PlaceIndex:
    """Places of the current city with their keywords, ready for matching."""
    places = db.query(
        Place.id, Place.place_name, Place.place_address, Place.main_place_id
    ).all()
    return PlaceIndex.build(places, _load_place_keywords(db))


def _match_place(place_index: PlaceIndex, address=None, title=None):
    """place_id by keyword, then venue name, then building; None if unsure."""
    if not (address or title):
        return None
    return place_index.match(address, title)


def _load_place_category_overrides(db) -> dict:
    """Map place_id -> (category_name, category_id) for places that pin a category.

    A place can force the category of every event scraped there (e.g. a standup
    club tagged 'Стэндап'), overriding the scraper's guess, which is often wrong
    — standup shows routinely arrive labeled 'Концерты'. category_id is resolved
    from the Category table by name (None if the name has no matching Category).
    Helper — always called with db from an outer @db_session function.
    """
    name_to_id = {name: cid for cid, name in db.query(Category.id, Category.name).all()}
    rows = (
        db.query(Place.id, Place.category)
        .filter(Place.category.isnot(None), Place.category != "")
        .all()
    )
    overrides = {}
    for place_id, category in rows:
        name = category.strip()
        if name:
            overrides[place_id] = (name, name_to_id.get(name))
    return overrides


def _apply_place_category_override(event_dict: dict, overrides: dict) -> None:
    """Override an event's category from its matched place's forced category.

    Mutates event_dict in place. Must run after place_id is resolved and before
    scoring/dedup so they see the corrected category. No-op when the place has no
    forced category or the event has no place_id.
    """
    override = overrides.get(event_dict.get('place_id'))
    if not override:
        return
    name, category_id = override
    event_dict['category'] = name
    if category_id is not None:
        event_dict['main_category_id'] = category_id


@db_session
def find_place_by_address(db, address: str, title: str = None):
    """Find place_id for a single event by matching PlaceKeywords.

    Use this for one-off lookups (e.g. create_event_to_post).
    For batch inserts use _load_place_index() + _match_place() directly.
    """
    return _match_place(_load_place_index(db), address, title)


_CHILD_PLACE_HEAD_CHARS = 200

_QUOTED_PLACE_RE = re.compile(r"«([^»]{3,})»")
_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*")


def _child_place_keys(place_name: str) -> list:
    """How a child venue is named in event text, lowercased.

    «Гостиная «Сообщество»» → «сообщество»; «Студия 42 (Севкабель Порт)» →
    «студия 42». Keys shorter than 4 characters are dropped as too ambiguous.
    """
    name = (place_name or "").strip()
    keys = [m.strip() for m in _QUOTED_PLACE_RE.findall(name)]
    bare = _PAREN_RE.sub(" ", name).strip()
    if bare and not keys:
        keys.append(bare)
    return [k.lower() for k in keys if len(k) >= 4]


def _match_child_place(head_text: str, children) -> object:
    """The child Place whose name appears in ``head_text``, or None. Pure."""
    text = (head_text or "").lower()
    if not text:
        return None
    for child in children:
        if any(key in text for key in _child_place_keys(child.place_name)):
            return child
    return None


def _refine_to_child_place(db, place, event_data: dict):
    """A hub (New Holland, Sevkabel) → the room named at the top of the text.

    Venue-site scrapers only know the hub, so 51 of 52 New Holland events sat
    on «Новая Голландия» while their text opened with «…, «Сообщество»».
    Only existing child rows are used — places are created by hand.
    """
    if place is None:
        return None
    try:
        children = db.query(Place).filter(Place.main_place_id == place.id).all()
    except exc.SQLAlchemyError:
        db.rollback()
        return place
    if not children:
        return place
    head = (event_data.get('full_text') or '')[:_CHILD_PLACE_HEAD_CHARS]
    return _match_child_place(head, children) or place


def _resolve_place(db, event_data: dict, place_index=None):
    """Resolve a Place for an event: first by place_id, then by address.

    A hub is narrowed down to its child room when the text names one.

    Returns:
        Place ORM object or None.
    """
    if event_data.get('place_id'):
        place = db.query(Place).get(event_data['place_id'])
        if place:
            return _refine_to_child_place(db, place, event_data)

    address, title = event_data.get('address'), event_data.get('title')
    if not (address or title):
        return None

    if place_index is None:
        place_index = _load_place_index(db)
    place_id = _match_place(place_index, address, title)
    if place_id:
        return _refine_to_child_place(db, db.query(Place).get(place_id), event_data)
    return None


def _place_to_view(place):
    """Convert an ORM Place to a PlaceView for PostHelper."""
    from .helper.post_helper import PlaceView

    if place is None:
        return None
    return PlaceView(
        id=place.id,
        name=place.place_name or '',
        address=place.place_address or '',
        url=place.place_url or '',
        metro=place.place_metro or '',
        schedule_str=place.get_schedule_str(),
    )


def _resolve_place_view(db, event_data: dict, place_index=None):
    """Resolve a Place and return a PlaceView (or None)."""
    place = _resolve_place(db, event_data, place_index)
    return _place_to_view(place)


OTHER_CATEGORY_NAME = "Other"
UNCATEGORIZED_CATEGORY_ID = (
    2  # 'Без категории' — treated as fallback, re-resolved like NULL
)


def _get_or_create_other_category(db) -> Category:
    other = db.query(Category).filter(Category.name == OTHER_CATEGORY_NAME).first()
    if other:
        return other
    other = Category(name=OTHER_CATEGORY_NAME)
    db.add(other)
    db.flush()
    return other


def category_id_for_name(db, category_str: str | None) -> int | None:
    """Category id of an existing SubCategory named ``category_str``, else None.

    Read-only: never creates a SubCategory.
    """
    name = (category_str or "").strip()
    if not name:
        return None
    subcat = db.query(SubCategory).filter(SubCategory.name == name).first()
    return subcat.category_id if subcat is not None else None


def resolve_main_category_id(
    db,
    category_str: str | None,
    current_main_category_id: int | None = None,
    title: str = "",
    full_text: str = "",
    write: bool = True,
) -> int | None:
    """Port of Django Events2Post.save() + SubCategory.save() fallback.

    Rules (mirroring Django):
      1. If current_main_category_id is set AND != UNCATEGORIZED_CATEGORY_ID — keep it.
      2. Else if category_str matches a SubCategory.name — return its category_id.
         If that SubCategory has no category — attach it to Category('Other') (write).
      3. Else if category_str non-empty — create SubCategory + attach to 'Other' (write).
      4. Else (category_str empty/None) — fall back to keyword inference from title/full_text.
         Does NOT write to the DB in this branch (no name to store).

    Args:
        write: if False, only look up existing SubCategory; falls back to keyword
               guess when missing. Use for preview / no-side-effect calls.

    Returns: category_id or None.
    """
    if (
        current_main_category_id is not None
        and current_main_category_id != UNCATEGORIZED_CATEGORY_ID
    ):
        return current_main_category_id

    name = (category_str or "").strip()
    if not name:
        return resolve_category_id(
            main_category_id=None,
            category_str=None,
            title=title,
            full_text=full_text,
        )

    subcat = db.query(SubCategory).filter(SubCategory.name == name).first()
    if subcat is not None:
        if subcat.category_id is not None:
            return subcat.category_id
        if not write:
            return resolve_category_id(
                main_category_id=None,
                category_str=name,
                title=title,
                full_text=full_text,
            )
        other = _get_or_create_other_category(db)
        subcat.category_id = other.id
        db.flush()
        return other.id

    if not write:
        return resolve_category_id(
            main_category_id=None,
            category_str=name,
            title=title,
            full_text=full_text,
        )
    other = _get_or_create_other_category(db)
    subcat = SubCategory(name=name, category_id=other.id)
    db.add(subcat)
    db.flush()
    return other.id


######–-FINISH-–######

### Searching functions ###
######–----START----–######


_CATEGORY_NAME_TO_ID = {name.lower(): cid for cid, name in CATEGORY_ID_TO_NAME.items()}


@db_session
def search_events_by_string(db, string: str, limit: int):
    columns = [
        Events2Posts.id,
        Events2Posts.title,
        Events2Posts.place_id,
        Events2Posts.image,
        Events2Posts.main_category_id,
        Events2Posts.from_date,
        Events2Posts.to_date,
    ]

    query = db.query(*columns)

    # If the query is exactly a category name ("Концерты"), filter by
    # main_category_id; otherwise fall back to a title substring match.
    category_id = _CATEGORY_NAME_TO_ID.get(string.strip().lower())
    if category_id is not None:
        query = query.filter(Events2Posts.main_category_id == category_id)
    else:
        query = query.filter(Events2Posts.title.ilike(f"%{string}%"))

    # Only events still worth showing: publicly-valid status and not yet ended
    # (to_date so ongoing exhibitions still surface). Mirrors
    # get_events_by_date_and_category's predicate.
    today = datetime.now(timezone(timedelta(hours=3))).date()
    query = query.filter(
        Events2Posts.status.in_(('Posted', 'OnlyApi'))
        | ((Events2Posts.status == 'ReadyToPost') & Events2Posts.is_ready)
    ).filter(func.date(Events2Posts.to_date) >= today)

    # Soonest first; tie-break by editorial score so same-day picks the best.
    events = (
        query.order_by(Events2Posts.from_date.asc(), Events2Posts.score.desc())
        .limit(limit)
        .all()
    )
    return [dict(zip([column.name for column in columns], event)) for event in events]


@db_session
def search_places_by_name(db, name: str, limit: int):
    columns = Place.id, Place.place_name, Place.place_metro
    places = (
        db.query(*columns).filter(Place.place_name.ilike(f"%{name}%")).limit(limit).all()
    )
    result = [dict(zip([column.name for column in columns], place)) for place in places]
    return result


####––––––FINISH––––––####


### USER AUTH function ###
######–----START----–######
def _requested_city():
    """Home city for a new user: the city the request named."""
    return current_city() if is_city_set() else None


@db_session
def register_user(db, user_data: UserCreate):
    db_user = (
        db.query(DsnUser)
        .filter(
            or_(DsnUser.nickname == user_data.nickname, DsnUser.email == user_data.email)
        )
        .first()
    )
    if db_user:
        return None  # User already exists

    hashed_password = get_password_hash(user_data.password)

    new_user = DsnUser(
        nickname=user_data.nickname,
        email=user_data.email,
        hashed_password=hashed_password,
        full_name=user_data.full_name,
        is_active=True,
        city_id=_requested_city(),
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    new_user_dict = new_user.__dict__
    return new_user_dict


@db_session
def authenticate_user(db, nickname: str, password: str):
    """Login user with email and password."""

    db_user = db.query(DsnUser).filter(DsnUser.nickname == nickname).first()

    if not db_user:
        return None  # User not found

    if not verify_password(password, db_user.hashed_password):
        return None  # Wrong password
    new_user_dict = db_user.__dict__
    return new_user_dict


@db_session
def get_user_by_nickname(db, nickname: str) -> dict:
    row_user =  db.query(DsnUser).filter(DsnUser.nickname == nickname).first()
    return orm_to_dict(row_user) if row_user else None


@db_session
def update_user(db, nickname: str, user_update: UserUpdate) -> dict:
    db_user = db.query(DsnUser).filter(DsnUser.nickname == nickname).first()
    if not db_user:
        return None
    for key, value in user_update.model_dump(exclude_unset=True).items():
        setattr(db_user, key, value)
    db.commit()
    db.refresh(db_user)
    return orm_to_dict(db_user)


@db_session
def get_or_create_user_by_telegram_id(db, telegram_id: int, telegram_user_info: dict):
    """Looking for user by Telegram_ID or making a new user."""

    db_user = db.query(DsnUser).filter(DsnUser.telegram_id == telegram_id).first()

    if db_user:
        return orm_to_dict(db_user)

    full_name = ''
    if telegram_user_info.get('first_name', ''):
        full_name += telegram_user_info.get('first_name', '')
    if telegram_user_info.get('last_name', ''):
        if full_name:
            full_name += ' '
        full_name += telegram_user_info.get('last_name', '')
    nickname = 'tg_' + str(telegram_id)
    if telegram_user_info.get('username'):
        nickname = 'tg_' + telegram_user_info.get('username')

    hashed_password = get_password_hash(nickname + full_name)

    new_user = DsnUser(
        telegram_id=telegram_id,
        full_name=full_name,
        nickname=nickname,
        email=f"{telegram_id}@tg.me",
        hashed_password=hashed_password,
        is_active=True,
        city_id=_requested_city(),
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user.__dict__


####––––––FINISH––––––######


###### USER Functions ######
######–----START----–#######


@db_session
def add_event_to_user(db, user_id, event_id):
    user_event = DsnUserEvent(
        user_id=user_id, event_id=event_id, remind_datetime=None, remind_sent=False
    )
    db.add(user_event)
    db.commit()
    db.refresh(user_event)
    return user_event.__dict__


@db_session
def remove_event_from_user(db, user_id, event_id):
    user_event = (
        db.query(DsnUserEvent)
        .filter(DsnUserEvent.user_id == user_id, DsnUserEvent.event_id == event_id)
        .first()
    )
    if user_event:
        db.delete(user_event)
        db.commit()
        return True
    return False


@db_session
def get_event_by_id(db, event_id: int):
    """One Events2Posts row as a dict, or None."""
    event = db.query(Events2Posts).filter(Events2Posts.id == event_id).first()
    return orm_to_dict(event) if event else None


@db_session
def get_user_favourite_events(db, user_id):
    # A user's favourites span cities: read them all, whatever the request city.
    query = (
        db.query(DsnUserEvent)
        .options(joinedload(DsnUserEvent.event))
        .filter(DsnUserEvent.user_id == user_id)
        .execution_options(all_cities=True)
    )

    result = []
    for user_event in query.all():
        event = user_event.event
        if event is None:
            continue
        result.append(event.__dict__)
    return result


####––––––FINISH––––––######


###### EventsNotApproved Functions ######
######–--------START--------–#######

# Sources that contain raw text requiring AI analysis.
# Ticket platforms (timepad, radario, etc.) already provide structured data.
AI_SOURCES = ["telegram"]


@db_session
def get_new_telegram_posts(db, since: datetime, limit: int) -> list[dict]:
    """Read the city's unprocessed Telegram messages."""
    rows = (
        db.query(EventsNotApproved)
        .filter_by(source="TG", status="new", from_date=None)
        .filter(EventsNotApproved.explored_date >= since)
        .order_by(EventsNotApproved.explored_date, EventsNotApproved.id)
        .limit(limit)
        .all()
    )
    return orm_to_dict(rows)


@db_session
def complete_telegram_post(db, post_id: int, candidates: list[dict]) -> int:
    """Commit all candidates and the source message's status together."""
    post = (
        db.query(EventsNotApproved)
        .filter_by(id=post_id, source="TG", status="new")
        .with_for_update()
        .first()
    )
    if post is None:
        return 0
    if candidates:
        place_index = _load_place_index(db)
        scoring = _LazyScoring(db, exclude_not_approved_id=post.id)
        from .helper.telegram_candidates import mapped_place_fallback

        tg_cfg = settings.escraper_parameters.get("tg") or {}
        mapping = tg_cfg.get("channel_place_ids") or {}
        for candidate in candidates:
            matched_place = _match_place(place_index, candidate["address"], candidate["title"])
            fallback = None if matched_place else mapped_place_fallback(
                place_index, mapping, post.url, post.full_text, candidate, len(candidates)
            )
            data = {
                **candidate, "url": post.url, "image": post.image, "full_text": post.full_text,
                "explored_date": post.explored_date, "source": "telegram", "status": "new",
                "place_id": matched_place or fallback,
            }
            if fallback:
                # The index is already city-scoped; specify city again for the address lookup.
                place = db.query(Place).filter(
                    Place.id == fallback, Place.city_id == post.city_id,
                ).one_or_none()
                if place and place.place_address:
                    data["address"] = place.place_address
                elif not place:
                    data["place_id"] = None
            scoring.apply(data)
            db.add(EventsNotApproved(**data))
    post.status = "extracted" if candidates else "not_event"
    return len(candidates)


@db_session
def get_not_approved_events_for_processing(
    db, limit: int = 50, source: str = None, sources: List[str] = None
) -> List[dict]:
    """
    Retrieve events with status 'new' for AI processing.

    Parameters
    ----------
    limit : int
        Maximum number of events.
    source : str, optional
        Filter by a single source.
    sources : List[str], optional
        Filter by multiple sources.
        Defaults to AI_SOURCES (telegram, instagram, vk).

    Returns
    -------
    List[dict]
        List of events with fields: id, text, image, source.
    """
    query = db.query(EventsNotApproved).filter(
        EventsNotApproved.status == 'new', EventsNotApproved.full_text.isnot(None),
        ~((EventsNotApproved.source == 'TG') & EventsNotApproved.from_date.is_(None)),
        ~((EventsNotApproved.source == 'telegram')
          & func.coalesce(EventsNotApproved.event_id, '').like('TG-%')),
    )

    if source:
        query = query.filter(EventsNotApproved.source == source)
    elif sources:
        query = query.filter(EventsNotApproved.source.in_(sources))
    else:
        query = query.filter(EventsNotApproved.source.in_(AI_SOURCES))

    events = query.limit(limit).all()

    return [
        {"id": e.id, "text": e.full_text, "image": e.image, "source": e.source}
        for e in events
    ]


@db_session
def update_not_approved_event_status(db, event_id: int, status: str) -> bool:
    """
    Update the status of an event in EventsNotApproved.

    Parameters
    ----------
    event_id : int
        Event ID.
    status : str
        New status: 'new', 'extracted', 'not_event', 'pending', 'approved', 'rejected', 'spam', 'duplicate'.

    Returns
    -------
    bool
        True if updated successfully.
    """
    event = db.query(EventsNotApproved).filter_by(id=event_id).first()
    if event:
        event.status = status
        db.commit()
        return True
    return False


def _enrich_not_approved_event(db, event, enriched_data: dict) -> None:
    """Apply enriched fields to an already-loaded event. Does not commit."""
    allowed_fields = {
        "title",
        "address",
        "price",
        "price_int",
        "category",
        "from_date",
        "to_date",
        "url",
        "ticket_url",
    }

    for key, value in enriched_data.items():
        if key in allowed_fields and value is not None:
            setattr(event, key, value)

    # Resolve place_id from enriched address
    if enriched_data.get("address") and not event.place_id:
        event.place_id = _match_place(
            _load_place_index(db), enriched_data.get("address"), enriched_data.get("title")
        )


@db_session
def enrich_not_approved_event(db, event_id: int, enriched_data: dict) -> bool:
    """Update EventsNotApproved with AI-enriched data.

    Only non-empty values overwrite existing fields.
    """
    event = db.query(EventsNotApproved).filter_by(id=event_id).first()
    if not event:
        return False

    _enrich_not_approved_event(db, event, enriched_data)
    db.commit()
    return True


@db_session
def bulk_update_not_approved_status(db, updates: List[dict]) -> int:
    """
    Bulk update of statuses and (optionally) enriched data.

    Parameters
    ----------
    updates : List[dict]
        List of updates: [{"id": 1, "status": "extracted", "enriched": {...}}, ...]
        enriched — optional dict with fields to update.

    Returns
    -------
    int
        Number of updated records.
    """
    updated = 0
    for item in updates:
        event = db.query(EventsNotApproved).filter_by(id=item["id"]).first()
        if event:
            event.status = item["status"]
            enriched = item.get("enriched")
            if enriched:
                _enrich_not_approved_event(db, event, enriched)
            updated += 1
    db.commit()
    return updated


@db_session
def get_not_approved_event_by_id(db, event_id: int) -> dict:
    """Retrieve an event by ID."""
    event = db.query(EventsNotApproved).filter_by(id=event_id).first()
    if event:
        return {
            "id": event.id,
            "event_id": event.event_id,
            "title": event.title,
            "full_text": event.full_text,
            "image": event.image,
            "source": event.source,
            "status": event.status,
            "url": event.url,
            "from_date": event.from_date,
            "to_date": event.to_date,
            "price": event.price,
            "address": event.address,
            "category": event.category,
        }
    return None


@db_session
def find_events_by_event_ids(db, event_ids: List[str]) -> List[dict]:
    """Existing rows with these event_ids in Events2Posts and EventsNotApproved."""
    if not event_ids:
        return []
    found = []
    for table, model in (("events_events2post", Events2Posts),
                         ("events_eventsnotapprovednew", EventsNotApproved)):
        rows = (
            db.query(model.id, model.event_id, model.status, model.title)
            .filter(model.event_id.in_(event_ids))
            .all()
        )
        found += [
            {"table": table, "id": r.id, "event_id": r.event_id,
             "status": r.status, "title": r.title}
            for r in rows
        ]
    return found


@db_session
def create_not_approved_event(db, event_data: dict) -> int:
    """Create a record in EventsNotApproved."""
    event_data.setdefault("status", "new")
    result = create_event(db, event_data, EventsNotApproved)
    return result["id"]


@db_session
def create_event_to_post(db, event_data: dict) -> int:
    """Create a record in Events2Posts with an automatic queue value."""
    if "queue" not in event_data:
        last_q = (
            db.query(Events2Posts.queue)
            .filter_by(status='ReadyToPost')
            .order_by(Events2Posts.queue.desc())
            .first()
        )
        event_data["queue"] = (last_q[0] if last_q and last_q[0] is not None else 0) + 2
    event_data.setdefault("status", "draft")
    if not event_data.get("place_id"):
        event_data["place_id"] = find_place_by_address(
            address=event_data.get("address"),
            title=event_data.get("title"),
        )
    main_category_id = resolve_main_category_id(
        db,
        category_str=event_data.get("category"),
        current_main_category_id=event_data.get("main_category_id"),
        title=event_data.get("title", ""),
        full_text=event_data.get("full_text", ""),
    )
    if main_category_id is not None:
        event_data["main_category_id"] = main_category_id
    result = create_event(db, event_data, Events2Posts)
    return result["id"]


@db_session
def create_events_to_posts_bulk(db, events_data: List[dict]) -> List[int]:
    """Create multiple records in Events2Posts."""
    last_q = (
        db.query(Events2Posts.queue)
        .filter_by(status='ReadyToPost')
        .order_by(Events2Posts.queue.desc())
        .first()
    )
    queue_value = (last_q[0] if last_q and last_q[0] is not None else 0) + 2
    created_ids = []
    scorer = _LazyScoring(db)
    for event_data in events_data:
        event_data.setdefault("queue", queue_value)
        event_data.setdefault("status", "draft")
        main_category_id = resolve_main_category_id(
            db,
            category_str=event_data.get("category"),
            current_main_category_id=event_data.get("main_category_id"),
            title=event_data.get("title", ""),
            full_text=event_data.get("full_text", ""),
        )
        if main_category_id is not None:
            event_data["main_category_id"] = main_category_id
        scorer.apply(event_data)
        event = Events2Posts(**event_data)
        db.add(event)
        db.flush()
        created_ids.append(event.id)
        queue_value += 2
    db.commit()
    return created_ids


@db_session
def move_approved_to_posts(db, status: str = 'ReadyToPost') -> List[int]:
    """Move events with status 'approved' from NotApproved to Events2Posts and delete them from NotApproved.

    Args:
        status: target status in Events2Posts (default 'ReadyToPost'; e.g. 'OnlyApi'
                to push events to the API-only bucket without channel publication).
    """
    from .helper.post_helper import PostHelper

    skip_fields = {'id', 'status', 'approved'}
    source_columns = {c.key for c in EventsNotApproved.__table__.columns}
    target_columns = {c.key for c in Events2Posts.__table__.columns}
    shared_fields = (source_columns & target_columns) - skip_fields

    existing_event_ids = {eid for (eid,) in db.query(Events2Posts.event_id).all() if eid}

    candidates = (
        db.query(EventsNotApproved).filter(EventsNotApproved.status == 'approved').all()
    )

    last_q = (
        db.query(Events2Posts.queue)
        .filter_by(status='ReadyToPost')
        .order_by(Events2Posts.queue.desc())
        .first()
    )
    queue_value = (last_q[0] if last_q and last_q[0] is not None else 0) + 2
    place_index = _load_place_index(db)
    moved_ids = []

    for event in candidates:
        if event.event_id in existing_event_ids:
            db.delete(event)
            continue

        event_data = {
            field: getattr(event, field)
            for field in shared_fields
            if getattr(event, field, None) is not None
        }
        event_data['status'] = status
        event_data['queue'] = queue_value
        queue_value += 2

        # Resolve place
        place_view = _resolve_place_view(db, event_data, place_index)
        if place_view:
            event_data['place_id'] = place_view.id

        # prepared_text = original post; a new post is generated below
        event_data['prepared_text'] = event_data.get('post')
        helper = PostHelper(event_data, place=place_view)
        event_data['post'] = helper.post_markdown()
        main_category_id = resolve_main_category_id(
            db,
            category_str=event_data.get('category'),
            current_main_category_id=event_data.get('main_category_id'),
            title=event_data.get('title', ''),
            full_text=event_data.get('full_text', ''),
        )
        if main_category_id is not None:
            event_data['main_category_id'] = main_category_id
        price_int = PostHelper.price_int(event_data.get('price', ''))
        if price_int is not None:
            event_data['price_int'] = price_int

        new_event = Events2Posts(**event_data)
        db.add(new_event)
        db.flush()
        moved_ids.append(new_event.id)

        db.delete(event)
        existing_event_ids.add(event.event_id)

    db.commit()
    return moved_ids


@db_session
def remake_event_post(
    db, event_id: int, save: bool = False, prefer_category_str: bool = False,
    preserve_price_int: bool = False,
) -> dict:
    """Regenerate the post text for an event in Events2Posts.

    Args:
        event_id: ID of the event in Events2Posts.
        save: True — update the post in the DB; False — return the preview only.
        prefer_category_str: True — the ``category`` string is fresher than the
            stored ``main_category_id`` (it was just written by AI prep), so a
            known SubCategory mapping overrides it. Without this the id set at
            creation from the raw source category is sticky and AI's
            «Лекции» stays under «Культура».
        preserve_price_int: Keep the amount supplied by event preparation.

    Returns:
        dict with the regenerated post and resolved place_id.
    """
    from .helper.post_helper import PostHelper

    event = db.query(Events2Posts).filter_by(id=event_id).first()
    if not event:
        return None

    event_data = {
        c.key: getattr(event, c.key)
        for c in Events2Posts.__table__.columns
        if getattr(event, c.key, None) is not None
    }
    place_view = _resolve_place_view(db, event_data)
    if place_view:
        event_data['place_id'] = place_view.id

    helper = PostHelper(event_data, place=place_view)
    new_post = helper.post_markdown()
    place_id = place_view.id if place_view else event.place_id
    main_category_id = None
    if prefer_category_str:
        # Only an existing, attached SubCategory may override: an unknown
        # string would otherwise be created under 'Other' and demote the event.
        main_category_id = category_id_for_name(db, event_data.get('category'))
    if main_category_id is None:
        main_category_id = resolve_main_category_id(
            db,
            category_str=event_data.get('category'),
            current_main_category_id=event_data.get('main_category_id'),
            title=event_data.get('title', ''),
            full_text=event_data.get('full_text', ''),
        )
    price_int = event.price_int
    if not preserve_price_int:
        price_int = PostHelper.price_int(event.price) if event.price else None

    if save:
        event.post = new_post
        if place_id:
            event.place_id = place_id
        if main_category_id is not None:
            event.main_category_id = main_category_id
        if price_int is not None:
            event.price_int = price_int
        db.commit()

    return {
        "post": new_post,
        "place_id": place_id,
        "main_category_id": main_category_id,
        "price_int": price_int,
        "event_id": event_id,
        "saved": save,
    }


def _make_post_pipeline(
    db,
    event_data: dict,
    place_index=None,
    write_subcategory: bool = False,
) -> dict:
    """Shared pipeline used by single and bulk post-creation paths.

    Mutates event_data in place with resolved place_id (if any) and returns
    the computed values. write_subcategory controls whether the category
    resolver may insert new SubCategory rows.
    """
    from .helper.post_helper import PostHelper

    place_view = _resolve_place_view(db, event_data, place_index)
    if place_view:
        event_data['place_id'] = place_view.id

    helper = PostHelper(event_data, place=place_view)
    post = helper.post_markdown()
    main_category_id = resolve_main_category_id(
        db,
        category_str=event_data.get('category'),
        current_main_category_id=event_data.get('main_category_id'),
        title=event_data.get('title', ''),
        full_text=event_data.get('full_text', ''),
        write=write_subcategory,
    )
    price_int = PostHelper.price_int(event_data.get('price', ''))

    return {
        "post": post,
        "place_id": place_view.id if place_view else None,
        "main_category_id": main_category_id,
        "price_int": price_int,
    }


@db_session
def make_post_from_dict(db, event_data: dict) -> dict:
    """Generate a post from an arbitrary dict (preview only, no DB write).

    Args:
        event_data: dict with event fields (title, full_text, from_date, to_date,
                    address, price, url, etc.)

    Returns:
        dict with post, place_id, main_category_id, price_int.
    """
    return _make_post_pipeline(db, dict(event_data), write_subcategory=False)


def _error_entry(message: str) -> dict:
    return {
        "post": None,
        "place_id": None,
        "main_category_id": None,
        "price_int": None,
        "event_id": None,
        "saved": False,
        "error": message,
    }


def _taste_is_shared() -> bool:
    return (settings.scoring or {}).get('taste_scope', 'shared') != 'city'


@db_session
def bulk_make_and_save_posts(
    db,
    events_data: List[dict],
    save: bool = False,
    status: str = 'ReadyToPost',
) -> List[dict]:
    """bulk_create_post: each event is built and saved as its own city.

    Django sends ``city`` per event item (falling back to the request's city).
    Items are grouped by city, because place keywords and the queue tail are per
    city, and the results come back in the input order. A bad city fails only
    its own item.
    """
    from .city import validate_city
    from .city_context import UnknownCity

    results: List[Optional[dict]] = [None] * len(events_data)
    groups: Dict[str, List[int]] = {}
    for index, raw in enumerate(events_data):
        code = (raw or {}).get('city') or current_city()
        try:
            code = validate_city(code)
        except UnknownCity as e:
            results[index] = _error_entry(str(e))
            continue
        groups.setdefault(code, []).append(index)

    for code, indexes in groups.items():
        with use_city(code):
            city_results = _bulk_make_and_save_posts_for_city(
                db, [events_data[i] for i in indexes], save=save, status=status
            )
        for index, entry in zip(indexes, city_results):
            results[index] = entry

    if save:
        db.commit()
    return results


def _bulk_make_and_save_posts_for_city(
    db,
    events_data: List[dict],
    save: bool = False,
    status: str = 'ReadyToPost',
) -> List[dict]:
    """Bulk variant of make_post_from_dict (+ optional save to Events2Posts).

    Per event runs _make_post_pipeline (same as the single-item endpoint).
    If save=True — also inserts a row into Events2Posts (queue auto-assigned,
    is_ready left NULL unless explicitly provided, so AI prep picks the event up).
    Per-event errors are captured and reported without aborting the batch.

    Args:
        events_data: list of event dicts.
        save: True — write to DB; False — preview only.
        status: target status when saving (default 'ReadyToPost').

    Returns:
        List of dicts, one per input event: {post, place_id, main_category_id,
        price_int, event_id (or None), saved, error (or None)}.
    """
    place_index = _load_place_index(db)

    queue_value = None
    if save:
        last_q = (
            db.query(Events2Posts.queue)
            .filter_by(status='ReadyToPost')
            .order_by(Events2Posts.queue.desc())
            .first()
        )
        queue_value = (last_q[0] if last_q and last_q[0] is not None else 0) + 2

    target_columns = {c.key for c in Events2Posts.__table__.columns}
    # 'id' must be auto-assigned by the DB; callers must not override it.
    insertable_columns = target_columns - {'id'}
    results: List[dict] = []
    scorer = _LazyScoring(db)

    for raw in events_data:
        try:
            event_data = dict(raw)
            pipeline = _make_post_pipeline(
                db,
                event_data,
                place_index=place_index,
                write_subcategory=save,
            )

            entry = {**pipeline, "event_id": None, "saved": False, "error": None}

            if save:
                row_data = {
                    k: v for k, v in event_data.items() if k in insertable_columns
                }
                row_data['post'] = pipeline['post']
                row_data['city_id'] = current_city()
                if pipeline['main_category_id'] is not None:
                    row_data['main_category_id'] = pipeline['main_category_id']
                if pipeline['price_int'] is not None:
                    row_data['price_int'] = pipeline['price_int']
                row_data.setdefault('status', status)
                row_data.setdefault('queue', queue_value)
                queue_value = (queue_value or 0) + 2
                scorer.apply(row_data)

                new_event = Events2Posts(**row_data)
                db.add(new_event)
                db.flush()
                entry["event_id"] = new_event.id
                entry["saved"] = True

            results.append(entry)
        except Exception as e:
            results.append(_error_entry(str(e)))

    return results


@db_session
def auto_promote_high_score_events(
    db,
    min_score: int = 70,
    limit: int = 20,
    uncategorized_min_score: int = 80,
    social_min_score: int = 80,
    status: str = 'ReadyToPost',
) -> List[int]:
    """Move high-scoring events from NotApproved to Events2Posts (draft).

    Selects events with score >= min_score, from_date in the future,
    status 'new' or 'extracted', and not yet present in Events2Posts.

    uncategorized_min_score: threshold for events without a category or with "Без категории"
    social_min_score: threshold for events from social networks (vk, telegram, instagram)
    status: target status in Events2Posts (default 'ReadyToPost'; pass 'OnlyApi'
            to bypass the channel and expose events only via the API).
    """
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)
    _social_sources = ['vk', 'telegram', 'instagram']

    candidates = (
        db.query(EventsNotApproved)
        .filter(
            EventsNotApproved.score >= min_score,
            EventsNotApproved.from_date > msk_now,
            EventsNotApproved.status.in_(['new', 'extracted']),
            EventsNotApproved.source != 'TG',
            # Collected Telegram events use the separate, embedding-gated OnlyApi route.
            ~_telegram_promotion_source(),
            # Social networks require a higher score
            or_(
                ~EventsNotApproved.source.in_(_social_sources),
                EventsNotApproved.score >= social_min_score,
            ),
        )
        .order_by(EventsNotApproved.score.desc())
        .all()
    )
    candidates = [
        e
        for e in candidates
        if e.score >= uncategorized_min_score
        or has_known_category(e.category, e.title, e.full_text)
    ]

    from .helper.geo.events import filter_candidate_events_geography
    candidates = filter_candidate_events_geography(db, candidates)[:limit]

    promoted_ids = _promote_not_approved(db, candidates, status)
    db.commit()
    return promoted_ids


def has_known_category(
    category_str: Optional[str], title: str = '', full_text: str = ''
) -> bool:
    """True when the event has a real category: an explicit string or one inferred from text.

    "Без категории" (id 2) does not count as a category.
    """
    if category_str and category_str.strip() and category_str != 'Без категории':
        return True
    cat_id = resolve_category_id(None, category_str, title or '', full_text or '')
    return cat_id is not None and cat_id != UNCATEGORIZED_CATEGORY_ID


def _telegram_promotion_source():
    # The collector uses TG- plus a 24-character digest. Keep legacy/manual
    # Telegram imports on their existing moderation path.
    return and_(
        EventsNotApproved.source == "telegram",
        EventsNotApproved.event_id.isnot(None),
        EventsNotApproved.event_id.like("TG-" + "_" * 24),
    )


def _pending_telegram_promotion(db):
    return db.query(EventsNotApproved).filter(
        _telegram_promotion_source(),
        EventsNotApproved.status == "new",
        EventsNotApproved.from_date > datetime.now(timezone.utc),
        func.length(func.trim(EventsNotApproved.title)) > 0,
    )


@db_session
def get_telegram_promotion_ids(db, limit: int = 50) -> List[int]:
    """Old and newly extracted candidates, nearest occurrence first."""
    return [
        row.id
        for row in _pending_telegram_promotion(db)
        .with_entities(EventsNotApproved.id)
        .order_by(EventsNotApproved.from_date, EventsNotApproved.id)
        .limit(max(0, min(50, int(limit))))
        .all()
    ]


@db_session
def promote_telegram_candidates(db, ids: List[int], embedding_model: str) -> List[int]:
    """Only expose current-model, embedded candidates to the normal dedup gates."""
    if not ids or not embedding_model:
        return []
    rows = (
        _pending_telegram_promotion(db)
        .filter(
            EventsNotApproved.id.in_(ids),
            EventsNotApproved.embedding.isnot(None),
            EventsNotApproved.embedding_model == embedding_model,
        )
        .order_by(EventsNotApproved.score.desc().nullslast(), EventsNotApproved.id)
        .with_for_update(skip_locked=True)
        .all()
    )
    return _promote_not_approved(db, rows, "OnlyApi", routing_reason="telegram_digest")


def _telegram_same_session_id(db, data):
    """Catch exact-occurrence reposts also when the canonical event has no vector."""
    from .helper.telegram_candidates import channel_handle
    from .scoring import normalize_title_tokens

    start = data.get("from_date")
    title = data.get("title") or ""
    core = normalize_title_tokens(title)
    if not start or not core:
        return None
    channel = channel_handle(data.get("url"))
    place = data.get("place_id")
    filters = []
    if place:
        filters.append(Events2Posts.place_id == place)
    if channel:
        filters.append(Events2Posts.source == "telegram")
    if not filters:
        return None

    rows = (
        db.query(Events2Posts.id, Events2Posts.title, Events2Posts.url, Events2Posts.place_id)
        .filter(
            Events2Posts.status.in_(("Posted", "ReadyToPost", "OnlyApi")),
            Events2Posts.from_date == start,
            or_(*filters),
        )
        .order_by(Events2Posts.id)
        .all()
    )
    numbers = re.findall(r"\d+", title)
    for row in rows:
        same_venue = place and row.place_id == place
        same_channel = (
            channel and channel_handle(row.url) == channel
            and not (place and row.place_id and row.place_id != place)
        )
        if (same_venue or same_channel) and normalize_title_tokens(row.title) == core:
            if re.findall(r"\d+", row.title or "") == numbers:
                return row.id
    return None


def _promote_not_approved(db, candidates, status: str, *, routing_reason=None) -> List[int]:
    """Copy NotApproved rows into Events2Posts with `status`, applying the dedup gates.

    Exhibition and embedding duplicates with overlapping dates are marked
    'duplicate' in NotApproved; re-runs on new dates go to OnlyApi. Promoted
    rows are deleted from NotApproved. The caller commits.
    """
    from .helper.post_helper import PostHelper

    scoring_cfg = getattr(settings, "scoring", {}) or {}
    emb_max_distance = scoring_cfg.get("embedding_dedup_max_distance", 0.08)
    emb_lookup_days = scoring_cfg.get("embedding_dedup_lookup_days", 180)

    existing_event_ids = {eid for (eid,) in db.query(Events2Posts.event_id).all() if eid}

    shared_fields = [
        'event_id',
        'title',
        'full_text',
        'post',
        'image',
        'price',
        'price_int',
        'url',
        'ticket_url',
        'address',
        'from_date',
        'to_date',
        'category',
        'source',
        'place_id',
        'explored_date',
        'score',
        'score_breakdown',
        'embedding',
        'embedding_model',
        'embedding_updated_at',
    ]

    last_q = (
        db.query(Events2Posts.queue)
        .filter_by(status='ReadyToPost')
        .order_by(Events2Posts.queue.desc())
        .first()
    )
    queue_value = (last_q[0] if last_q and last_q[0] is not None else 0) + 2
    place_index = _load_place_index(db)
    promoted_ids = []

    for event in candidates:
        if event.event_id in existing_event_ids:
            if routing_reason == "telegram_digest":
                event.status = 'duplicate'
            continue

        event_data = {
            field: getattr(event, field)
            for field in shared_fields
            if getattr(event, field, None) is not None
        }
        event_data['status'] = status
        event_data['queue'] = queue_value
        if routing_reason is not None:
            bd = dict(parse_breakdown(event_data.get('score_breakdown')) or {})
            bd['routing'] = {'reason': routing_reason}
            event_data['score_breakdown'] = bd
        queue_value += 2

        place_view = _resolve_place_view(db, event_data, place_index)
        if place_view:
            event_data['place_id'] = place_view.id

        event_data['prepared_text'] = event_data.get('post')
        helper = PostHelper(event_data, place=place_view)
        event_data['post'] = helper.post_markdown()
        main_category_id = resolve_main_category_id(
            db,
            category_str=event_data.get('category'),
            current_main_category_id=event_data.get('main_category_id'),
            title=event_data.get('title', ''),
            full_text=event_data.get('full_text', ''),
        )
        if main_category_id is not None:
            event_data['main_category_id'] = main_category_id
        price_int = PostHelper.price_int(event_data.get('price', ''))
        if price_int is not None:
            event_data['price_int'] = price_int

        if routing_reason == "telegram_digest":
            same_session_id = _telegram_same_session_id(db, event_data)
            if same_session_id:
                _enrich_event_from_duplicate(db, same_session_id, event_data)
                event.status = 'duplicate'
                existing_event_ids.add(event.event_id)
                continue

        dup_id = find_exhibition_duplicate(
            db=db,
            title=event_data.get('title', ''),
            place_id=event_data.get('place_id'),
            main_category_id=event_data.get('main_category_id'),
        )
        run_parent_id = find_run_parent(
            db=db,
            event=event_data,
            embedding=event.embedding,
            embedding_model=event.embedding_model,
            max_distance=emb_max_distance,
        )
        if dup_id or run_parent_id:
            event.status = 'duplicate'
            existing_event_ids.add(event.event_id)
            continue

        emb_dup = find_embedding_duplicate(
            db=db,
            embedding=event.embedding,
            embedding_model=event.embedding_model,
            from_date=event_data.get('from_date'),
            to_date=event_data.get('to_date'),
            max_distance=emb_max_distance,
            lookup_days=emb_lookup_days,
        )
        if emb_dup:
            if is_same_run(emb_dup, event_data.get('main_category_id')):
                _enrich_event_from_duplicate(db, emb_dup['id'], event_data)
                event.status = 'duplicate'
                existing_event_ids.add(event.event_id)
                continue
            event_data['status'] = 'OnlyApi'
            bd = dict(parse_breakdown(event_data.get('score_breakdown')) or {})
            bd['routing'] = {'reason': 'repeat'}
            event_data['score_breakdown'] = bd

        new_event = Events2Posts(**event_data)
        db.add(new_event)
        db.flush()
        promoted_ids.append(new_event.id)

        db.delete(event)
        existing_event_ids.add(event.event_id)

    return promoted_ids


@db_session
def route_mid_score_to_api(db, cfg: Optional[dict] = None, dry_run: bool = False) -> dict:
    """Promote evidenced mid-score NotApproved events straight into OnlyApi."""
    from .helper import mid_score_filter
    from .scoring import parse_breakdown

    cfg = {**mid_score_filter.DEFAULTS, **(cfg or {})}
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)

    history_from = msk_now - timedelta(days=cfg["history_days"])
    history_rows = (
        db.query(
            Events2Posts.url,
            Events2Posts.ticket_url,
            Events2Posts.place_id,
            Events2Posts.status,
            Events2Posts.post_url,
        )
        .filter(
            Events2Posts.explored_date >= history_from,
            Events2Posts.status.in_(['Posted', 'Spam']),
        )
        .all()
    )
    stats = mid_score_filter.organizer_stats(row._asdict() for row in history_rows)

    rows = (
        db.query(EventsNotApproved)
        .filter(
            EventsNotApproved.status.in_(['new', 'extracted']),
            EventsNotApproved.from_date > msk_now,
            EventsNotApproved.score >= min(cfg["min_score"], cfg["listed_min_score"]),
            EventsNotApproved.score <= cfg["max_score"],
            # Social posts are raw text: no organizer account to trust.
            ~EventsNotApproved.source.in_(['vk', 'telegram', 'instagram', 'TG', 'VK']),
        )
        .all()
    )
    by_id = {row.id: row for row in rows}
    events = []
    for row in rows:
        breakdown = parse_breakdown(row.score_breakdown) or {}
        events.append(
            {
                'id': row.id,
                'score': row.score,
                'taste': breakdown.get('taste'),
                'category_id': resolve_category_id(
                    None, row.category, row.title or '', row.full_text or ''
                ),
                'url': row.url,
                'ticket_url': row.ticket_url,
                'place_id': row.place_id,
                'title': row.title,
            }
        )

    selected = mid_score_filter.select_candidates(events, stats, cfg)
    preview = [
        {
            'id': event['id'],
            'score': event['score'],
            'taste': event['taste'],
            'reason': reason,
            'organizer': mid_score_filter.organizer_key(
                event['url'], event['ticket_url'], event['place_id']
            ),
            'title': event['title'],
        }
        for event, reason in selected
    ]
    if dry_run or not selected:
        return {'promoted_ids': [], 'selected': preview, 'dry_run': dry_run}

    promoted_ids = _promote_not_approved(
        db, [by_id[event['id']] for event, _ in selected], 'OnlyApi'
    )
    db.commit()
    return {'promoted_ids': promoted_ids, 'selected': preview, 'dry_run': False}


@db_session
def get_telegram_review_candidates(db, limit: int = 10) -> List[dict]:
    """Preview shortlist only; source facts and venue must support the extracted start.

    Prefer the next seven days, stable extracted TG IDs, a known venue, and a
    concrete source date/time. Ambiguous or duplicate records remain manual.
    """
    from .helper.telegram_candidates import channel_handle, source_has_start

    limit = max(0, min(10, int(limit)))
    if not limit:
        return []
    now = datetime.now(timezone.utc)
    until = now + timedelta(days=7)
    rows = db.query(EventsNotApproved).filter(
        EventsNotApproved.source == "telegram",
        EventsNotApproved.event_id.like("TG-%"),
        EventsNotApproved.status == "new",
        EventsNotApproved.score >= 40,
        EventsNotApproved.from_date > now,
        EventsNotApproved.from_date <= until,
        EventsNotApproved.place_id.isnot(None),
    ).order_by(EventsNotApproved.from_date.asc(), EventsNotApproved.score.desc()).limit(50).all()
    places = {row.place_id for row in rows}
    if not places:
        return []
    approved = db.query(Events2Posts).filter(
        Events2Posts.place_id.in_(places),
        Events2Posts.status.in_(("ReadyToPost", "Posted", "OnlyApi")),
        Events2Posts.from_date >= now - timedelta(days=1),
        Events2Posts.from_date <= until + timedelta(days=1),
    ).all()
    siblings = db.query(EventsNotApproved).filter(
        EventsNotApproved.source == "telegram",
        EventsNotApproved.place_id.in_(places),
        EventsNotApproved.status.in_(("new", "approved", "extracted")),
        EventsNotApproved.from_date >= now - timedelta(days=1),
        EventsNotApproved.from_date <= until + timedelta(days=1),
    ).all()

    def near_duplicate(a, b):
        if not a.from_date or not b.from_date or a.place_id != b.place_id:
            return False
        return (abs(a.from_date - b.from_date) <= timedelta(hours=12)
                and title_containment(a.title, b.title) >= 0.8)

    checked = []
    for row in rows:
        if not re.fullmatch(r"TG-[0-9a-f]{24}", row.event_id or ""):
            continue
        if not channel_handle(row.url) or not source_has_start(row.full_text, row.from_date):
            continue
        if any(near_duplicate(row, event) or row.event_id == event.event_id
               for event in approved):
            continue
        if any(other.id != row.id and near_duplicate(row, other)
               for other in siblings):
            # Both candidates need reconciliation; do not silently select a winner.
            continue
        checked.append(row)
        if len(checked) == limit:
            break
    return [{field: getattr(row, field) for field in _default_event_fields(EventsNotApproved)}
            for row in checked]


@db_session
def get_mid_score_events_sample(
    db, min_score: int = 40, max_score: int = 69, sample_size: int = 10,
    exclude_telegram: bool = False,
) -> List[dict]:
    """Random sample of mid-score events for AI moderation."""
    from sqlalchemy.sql.expression import func as sql_func

    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)

    query = db.query(EventsNotApproved).filter(
        EventsNotApproved.score >= min_score,
        EventsNotApproved.score <= max_score,
        EventsNotApproved.from_date > msk_now,
        EventsNotApproved.status.in_(['new', 'extracted']),
        EventsNotApproved.source != 'TG',
        ~_telegram_promotion_source(),
    )
    if exclude_telegram:
        query = query.filter(EventsNotApproved.source != "telegram")
    events = query.order_by(sql_func.random()).limit(sample_size).all()

    return [
        {field: getattr(e, field) for field in _default_event_fields(EventsNotApproved)}
        for e in events
    ]


@db_session
def auto_reject_low_score_events(db, max_score: int = 39) -> int:
    """Auto-reject events with a very low score."""
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)

    count = (
        db.query(EventsNotApproved)
        .filter(
            EventsNotApproved.score.isnot(None),
            EventsNotApproved.score <= max_score,
            EventsNotApproved.from_date > msk_now,
            EventsNotApproved.status.in_(['new', 'extracted']),
            EventsNotApproved.source != 'TG',
            ~_telegram_promotion_source(),
        )
        .update({'status': 'rejected'}, synchronize_session=False)
    )
    db.commit()
    return count


@db_session
def distribute_event_queue(db, protect_first=None) -> int:
    """Compatibility entry point for the unified schedule planner."""
    cfg = dict(settings.route_unschedulable or {})
    if protect_first is not None:
        cfg['protect_first'] = protect_first
    return len(schedule_channel_events(db=db, cfg=cfg, dry_run=False, reselect=False)['assignments'])


@db_session
def route_events_to_api(
    db,
    min_score: int = 55,
    hard_min_score: int = 35,
    low_category_ids: List[int] = None,
    far_days: int = 21,
    far_min_score: int = 75,
    limit: int = 100,
    min_channel_queue: int = 20,
) -> List[int]:
    """Remove low-priority events from the channel: ReadyToPost+is_ready IS NULL → OnlyApi.

    An event is a candidate if any of the following is true:
      - score < hard_min_score (junk)
      - score < min_score AND main_category_id IN low_category_ids
      - from_date > now + far_days AND score < far_min_score (far away *and* weak)

    Safety floor: if fewer than min_channel_queue events with
    (ReadyToPost & is_ready=True) are scheduled in the next 7 days, skip this run.

    Returns a list of IDs of the moved events.

    # TODO: optional AI prep for OnlyApi — for now we rely on the post field
    # filled by PostHelper.post_markdown() in auto_promote_high_score_events / add_events_to_post.
    """
    low_category_ids = low_category_ids or []
    msk_now = datetime.now(timezone.utc) + timedelta(hours=3)

    channel_window_end = msk_now + timedelta(days=7)
    channel_ready_count = (
        db.query(func.count(Events2Posts.id))
        .filter(
            Events2Posts.status == 'ReadyToPost',
            Events2Posts.is_ready.is_(True),
            Events2Posts.from_date >= msk_now,
            Events2Posts.from_date < channel_window_end,
        )
        .scalar()
    )
    if channel_ready_count < min_channel_queue:
        return []

    far_cutoff = msk_now + timedelta(days=far_days)

    criteria = [Events2Posts.score < hard_min_score]
    if low_category_ids:
        criteria.append(
            and_(
                Events2Posts.score < min_score,
                Events2Posts.main_category_id.in_(low_category_ids),
            )
        )
    criteria.append(
        and_(
            Events2Posts.from_date > far_cutoff,
            Events2Posts.score < far_min_score,
        )
    )

    candidates = (
        db.query(Events2Posts)
        .filter(
            Events2Posts.status == 'ReadyToPost',
            Events2Posts.is_ready.is_(None),
            Events2Posts.from_date >= msk_now,
            or_(*criteria),
        )
        .order_by(asc(Events2Posts.score))
        .limit(limit)
        .all()
    )

    routed_ids = []
    for event in candidates:
        if routing_locked(event.score_breakdown):
            continue
        bd = dict(parse_breakdown(event.score_breakdown) or {})
        bd["routing"] = {"reason": "low_priority"}
        event.score_breakdown = bd
        event.status = 'OnlyApi'
        event.post_date = None
        routed_ids.append(event.id)

    if routed_ids:
        db.commit()
    return routed_ids



@db_session
def get_posting_slots(db, kind: str):
    """Posting slots of ``kind`` as ``[(start_weekday, end_weekday, time)]``.

    ``None`` means "slot kinds are not known here": the ``kind`` column is not
    migrated yet (or the query failed), and callers fall back to their old
    behaviour. ``[]`` means the table is migrated but has no slot of this kind.
    The two must not be conflated: an empty event list is a real "post nothing".
    """
    try:
        rows = (
            db.query(
                PostingTime.start_weekday,
                PostingTime.end_weekday,
                PostingTime.posting_time,
            )
            .filter(PostingTime.kind == kind, PostingTime.posting_time.isnot(None))
            .all()
        )
    except exc.SQLAlchemyError as e:
        db.rollback()
        log.warning(f"Posting slots ({kind}) unavailable, using fallback: {e}")
        return None
    return [(int(r[0]), int(r[1]), r[2]) for r in rows]


def _channel_schedule_plan(rows, slots, cfg, now):
    """Match candidates to real slots; return a read-only, reviewable plan."""
    from zoneinfo import ZoneInfo
    from .scoring import can_return_to_channel, is_talk_event

    tz = ZoneInfo(getattr(settings, 'timezone', None) or 'Europe/Moscow')
    now = _as_utc(now)
    preserve = cfg.get('preserve_schedule', False)
    slots_only = cfg.get('slots_only', False)
    editorial = cfg.get('editorial_slots', False)
    today = now.astimezone(tz).date()
    horizon = max(1, min(90, int(cfg.get('horizon_days', 14))))
    end = datetime.combine(today + timedelta(days=horizon), datetime.min.time(), tzinfo=tz)
    times = sorted({datetime.combine(today + timedelta(days=d), t, tzinfo=tz)
                    for d in range(horizon) for start, stop, t in slots
                    if (start == -1 or start <= (today + timedelta(days=d)).weekday() <= stop)
                    and datetime.combine(today + timedelta(days=d), t, tzinfo=tz) > now})
    ready = sorted((e for e in rows if e.status == 'ReadyToPost'),
                   key=lambda e: (e.queue is None, e.queue or 0, e.id))
    protected = {e.id for e in ready[:max(0, int(cfg.get('protect_first', 2)))]}
    protected.update(e.id for e in ready if routing_locked(e.score_breakdown))
    manual_slots = {e.id for e in ready if isinstance(
        (parse_breakdown(e.score_breakdown) or {}).get('manual_schedule'), dict)}
    protected.update(manual_slots)
    if preserve:
        protected.update(e.id for e in ready if e.post_date and _as_utc(e.post_date) > now)
    by_id = {e.id: e for e in rows}
    lead = timedelta(hours=max(0, int(cfg.get('min_lead_hours', 24))))
    advance = timedelta(days=max(1, int(cfg.get('max_advance_days', 21))))
    windows, deadlines = {}, {}
    for e in rows:
        start, stop = _as_utc(e.from_date), _as_utc(e.to_date)
        if (not start or not stop or stop <= now
                or has_source_conflict(e.score_breakdown)):
            windows[e.id] = []
            continue
        multi_day = stop - start >= timedelta(days=2)
        notice = timedelta(0) if routing_locked(e.score_breakdown) or e.id in manual_slots else lead
        deadline = stop if multi_day else min(stop, start - notice)
        deadlines[e.id] = deadline
        windows[e.id] = [i for i, t in enumerate(times)
                         if t >= start - advance and t <= deadline and t < stop
                         and (multi_day or t < start)]
    # A post already sent a few minutes ahead of its scheduled time owns its slot.
    occupied = {i for i, t in enumerate(times) for e in rows
                if e.status == 'Posted' and _as_utc(e.post_date) == t
                and (slots_only or not can_return_to_channel(e.status, e.score, e.score_breakdown))}
    owners, fixed, warnings = {}, set(), []
    held_slots = {i for e in ready if e.id in protected for i in windows[e.id]
                  if _as_utc(e.post_date) == times[i]} if preserve else set()
    reserved = sorted(ready, key=lambda e: (e.id not in manual_slots, e.queue is None, e.queue or 0, e.id))
    for e in reserved:
        if e.id not in protected:
            continue
        available = [i for i in windows[e.id] if i not in occupied and i not in owners]
        current = _as_utc(e.post_date)
        if e.id in manual_slots:
            requested = (parse_breakdown(e.score_breakdown) or {})['manual_schedule'].get('post_date')
            if requested:
                try:
                    current = _as_utc(datetime.fromisoformat(requested))
                except (ValueError, TypeError):
                    warnings.append({'id': e.id, 'reason': 'invalid_manual_slot'})
        index = next((i for i in available if times[i] == current), None)
        fallback = [i for i in available if i not in held_slots]
        if index is None and fallback:
            index = fallback[0]
        if index is None:
            warnings.append({'id': e.id, 'reason': 'protected_without_valid_slot'})
        else:
            owners[index] = e.id
            fixed.add(e.id)
    pool = [e for e in rows if e.id not in protected and
            (e.status == 'ReadyToPost' or (not preserve and not slots_only
             and can_return_to_channel(e.status, e.score, e.score_breakdown)))]
    chosen = list(fixed)

    def place(event_id, seen):
        for index in reversed(windows[event_id]):
            if index in seen or index in occupied:
                continue
            seen.add(index)
            owner = owners.get(index)
            if owner is None or (owner not in fixed and place(owner, seen)):
                owners[index] = event_id
                return True
        return False

    while pool:
        talks = sum(is_talk_event(by_id[i].title, by_id[i].category) for i in chosen)
        allowance = max(2, math.ceil((len(chosen) + 1) * 2 / 7))
        def rank(e):
            if preserve:
                return (-(e.queue if e.queue is not None else 10**12), -e.id)
            diversity = 8 if talks >= allowance and is_talk_event(e.title, e.category) else 0
            incumbent = int(cfg.get('switch_margin', 5)) if e.status == 'ReadyToPost' else 0
            prepared = bool(e.is_ready) if editorial else False
            return (prepared, (e.score or 0) + incumbent - diversity, -e.id)
        event = max(pool, key=rank)
        pool.remove(event)
        if place(event.id, set()):
            chosen.append(event.id)
    # Compact the feasible matching, keeping urgent events before flexible ones.
    matched = dict(owners)
    pending = set(owners.values()) - fixed
    compact = {i: event_id for i, event_id in owners.items() if event_id in fixed}
    for index in range(len(times)):
        if index in occupied or index in compact:
            continue
        eligible = [i for i in pending if index in windows[i]]
        if eligible:
            previous = [by_id[compact[i]].main_category_id for i in (index - 2, index - 1)
                        if editorial and i in compact]
            repeated = previous[0] if len(previous) == 2 and previous[0] == previous[1] else None
            event_id = min(eligible, key=lambda i: (
                repeated is not None and by_id[i].main_category_id == repeated,
                deadlines[i], -(by_id[i].score or 0), i,
            ))
            compact[index] = event_id
            pending.remove(event_id)
    owners = matched if pending else compact
    selected = set(owners.values())
    changes = []
    runway = today + timedelta(days=max(0, int(cfg.get('min_runway_days', 1))))
    for e in ready:
        if (preserve or slots_only or e.id in selected or e.id in protected
                or has_source_conflict(e.score_breakdown)):
            continue
        stop = _as_utc(e.to_date)
        # Future opportunities outside the planning horizon remain queued, undated.
        if stop and stop > now and stop.astimezone(tz).date() >= runway and deadlines.get(e.id, end) < end:
            changes.append({'id': e.id, 'status': 'OnlyApi', 'reason': 'capacity'})
    for event_id in sorted(selected):
        if by_id[event_id].status != 'ReadyToPost':
            changes.append({'id': event_id, 'status': 'ReadyToPost', 'reason': 'editorial'})
    assignments = [{'id': owners[i], 'post_date': times[i].isoformat()}
                   for i in sorted(owners)]
    for e in ready:
        if e.id not in selected and e.id not in protected:
            reason = 'source_conflict' if has_source_conflict(e.score_breakdown) else 'no_valid_slot_in_horizon'
            warnings.append({'id': e.id, 'reason': reason})
    result = {'changes': changes, 'assignments': assignments, 'warnings': warnings}
    if cfg.get('show_alternatives'):
        result['alternatives'] = [
            {'post_date': times[i].isoformat(), 'event_id': owners[i], 'candidates': [
                {'id': e.id, 'title': e.title, 'score': e.score}
                for e in sorted(ready, key=lambda e: (-(e.score or 0), e.id))
                if e.id not in protected and e.id != owners[i] and e.is_ready
                and i in windows[e.id]
            ][:3]}
            for i in sorted(owners) if times[i].date() < today + timedelta(days=7)
        ]
    return result


@db_session
def schedule_channel_events(db, cfg=None, dry_run=True, reselect=True):
    """The single owner of channel dates and capacity-based status changes."""
    from .scoring import can_return_to_channel
    if cfg is None:
        cfg = dict(settings.route_unschedulable or {})
        if current_city() == 'spb':
            cfg.setdefault('editorial_slots', True)
            cfg.setdefault('refresh_slots_on_change_limit', True)
    else:
        cfg = dict(cfg)
    cfg['preserve_schedule'] = not reselect
    cfg.setdefault('show_alternatives', dry_run and cfg.get('editorial_slots', False))
    slots = get_posting_slots(db=db, kind='event')
    if slots is None or not slots:
        return {'changes': [], 'assignments': [], 'warnings': [], 'routed_ids': [],
                'routed_count': 0, 'dry_run': dry_run, 'skipped': 'slots_unavailable' if slots is None else 'no_event_slots'}
    if not dry_run and db.get_bind().dialect.name == 'postgresql':
        from sqlalchemy import text
        db.execute(text('SELECT pg_advisory_xact_lock(hashtext(:scope))'),
                   {'scope': f'dsn:channel-schedule:{current_city()}'})
    now = datetime.now(timezone.utc)
    query = db.query(Events2Posts).filter(
        Events2Posts.status.in_(('ReadyToPost', 'OnlyApi', 'Posted')),
        or_(Events2Posts.status == 'ReadyToPost', Events2Posts.to_date > now),
    ).options(load_only(
        Events2Posts.id, Events2Posts.status, Events2Posts.score, Events2Posts.score_breakdown,
        Events2Posts.queue, Events2Posts.post_date, Events2Posts.from_date, Events2Posts.to_date,
        Events2Posts.title, Events2Posts.category, Events2Posts.embedding_model,
        Events2Posts.is_ready, Events2Posts.main_category_id,
    ))
    if not dry_run:
        query = query.with_for_update()
    rows = query.all()
    returning = [e.id for e in rows if reselect and can_return_to_channel(e.status, e.score, e.score_breakdown)]
    embeddings = dict(db.query(Events2Posts.id, Events2Posts.embedding).filter(Events2Posts.id.in_(returning)).all()) if returning else {}
    pool = []
    for e in rows:
        if not reselect and e.status == 'OnlyApi':
            continue
        if e.status == 'OnlyApi' or (reselect and e.status == 'Posted' and can_return_to_channel(e.status, e.score, e.score_breakdown)):
            if not can_return_to_channel(e.status, e.score, e.score_breakdown):
                continue
            dup = find_embedding_duplicate(db=db, embedding=embeddings.get(e.id),
                embedding_model=e.embedding_model, from_date=e.from_date, to_date=e.to_date,
                exclude_id=e.id, max_distance=(_get_scoring_config() or {}).get('embedding_dedup_max_distance', .08))
            if dup:
                continue
        pool.append(e)
    result = _channel_schedule_plan(pool, slots, cfg, now)
    result['dry_run'] = dry_run
    limit = max(0, int(cfg.get('limit', 30)))
    if limit and len(result['changes']) > limit:
        if not cfg.get('refresh_slots_on_change_limit'):
            result['skipped'] = 'change_limit'
            result['routed_ids'], result['routed_count'] = [], 0
            return result
        deferred = len(result['changes'])
        result = _channel_schedule_plan(pool, slots, {**cfg, 'slots_only': True}, now)
        result.update(dry_run=dry_run, routing_skipped='change_limit', deferred_routing_count=deferred)
    result['routed_ids'] = [c['id'] for c in result['changes'] if c['status'] == 'OnlyApi']
    result['routed_count'] = len(result['routed_ids'])
    if not dry_run:
        by_id = {e.id: e for e in rows}
        queue_values = sorted({e.queue for e in rows if e.status == 'ReadyToPost' and e.queue is not None})
        for change in result['changes']:
            e = by_id[change['id']]
            bd = dict(parse_breakdown(e.score_breakdown) or {})
            bd['routing'] = {'reason': change['reason']}
            e.score_breakdown = bd
            e.status = change['status']
        assigned = {a['id'] for a in result['assignments']}
        for e in rows:
            if e.status == 'ReadyToPost' and e.id not in assigned:
                e.post_date = None
            elif e.status != 'ReadyToPost' and e.id in result['routed_ids']:
                e.post_date = None
        ready_count = sum(e.status == 'ReadyToPost' for e in rows)
        while len(queue_values) < ready_count:
            queue_values.append((queue_values[-1] if queue_values else 0) + 2)
        for index, assignment in enumerate(result['assignments']):
            e = by_id[assignment['id']]
            e.queue = queue_values[index]
            e.post_date = datetime.fromisoformat(assignment['post_date'])
        deferred = sorted((e for e in rows if e.status == 'ReadyToPost' and e.id not in assigned),
                          key=lambda e: (e.queue is None, e.queue or 0, e.id))
        for index, e in enumerate(deferred, start=len(assigned)):
            e.queue = queue_values[index]
        db.commit()
    return result


@db_session
def rebalance_channel_queue(db, cfg=None, dry_run=True):
    """Compatibility entry point; scheduling has one implementation."""
    return schedule_channel_events(db=db, cfg=cfg, dry_run=dry_run)


@db_session
def route_unschedulable_events(db, cfg=None, dry_run=False, **legacy):
    """Compatibility entry point for the former capacity-only router."""
    config = {**(cfg if cfg is not None else settings.route_unschedulable or {}), **legacy} if legacy else cfg
    return schedule_channel_events(db=db, cfg=config, dry_run=dry_run)


@db_session
def find_unschedulable_events(db, protect_first=2, **legacy):
    """Compatibility preview of the unified plan's capacity removals."""
    cfg = {**(settings.route_unschedulable or {}), **legacy, 'protect_first': protect_first}
    result = schedule_channel_events(db=db, cfg=cfg, dry_run=True)
    ids = [c['id'] for c in result['changes'] if c['status'] == 'OnlyApi']
    columns = ('id', 'event_id', 'title', 'score', 'queue', 'is_ready', 'category', 'source', 'from_date', 'to_date')
    rows = db.query(*(getattr(Events2Posts, key) for key in columns)).filter(Events2Posts.id.in_(ids)).all()
    return [{key: value.isoformat() if isinstance(value, datetime) else value
             for key, value in row._asdict().items()} for row in rows]
