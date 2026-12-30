"""Themed digest posts: selection -> AI text -> budgeted render.

A theme is a row in ``ContentGeneratorFilterSet`` (``filter_type='semantic'``).
Candidates come either from the scored feed or from an embedding match on the
theme text; the venue cap, cooldown and relevance floor exist because a raw
nearest-neighbour list makes a repetitive digest.
"""

import json
import logging
import re
from datetime import datetime, time as dt_time, timedelta, timezone
from time import monotonic

from . import crud
from . import themes
from . import theme_prompts
from . import themes_rich
from .. import city_context
from .. import crud as dsn_crud
from .. import utils
from ..pydantic_models import EventRequestParameters
from ..helper.ai_helper import AIHelper
from ..helper.ai.prompts import capture_prompt_calls, captured_prompt_calls, prompt_context
from ..helper.ai.query_analyzer import _resolve_relative_range
from ..helper.ai.url_event_extractor import editorial_source_excerpt
from ..helper.dsn_parameters import DSNParameters
from ..helper.embeddings import EmbeddingClient, current_embedding_model_label
from ..helper.page_event import editorial_source_host
from ..helper.telegram_candidates import plain_text as telegram_plain_text
from ..settings.settings_loader import settings

log = logging.getLogger(__name__)

MSK_TZ = timezone(timedelta(hours=3))

#: Slack over what the prompt asks for: models overshoot by a few words, and
#: cutting at exactly the asked-for number ends mid-word.
INTRO_SLACK = 80


def _clean_intro(raw, intro_max):
    """Trim an intro to whole sentences rather than mid-word.

    A character cut left posts opening with "...если хочется просто смотреть
    кино, а не…", which reads worse than one sentence fewer.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    limit = int(intro_max) + INTRO_SLACK
    trimmed = themes.trim_sentences(text, limit)
    # A single over-long sentence survives trim_sentences untouched.
    if themes.visible_length(trimmed) > limit:
        return themes.shorten(trimmed, limit)
    return trimmed

PICKER_LABEL = "⭐ Сохранить в избранное"

#: No count: the web-app list is live, so its size is unknown when rendering.
DEFAULT_FOOTER_LABEL = "Все мероприятия — в приложении"

# Per-theme knobs, overridable from ``ContentGeneratorFilterSet.filter_params``.
DEFAULT_THEME_PARAMS = {
    "semantic_query": "",
    "range": "this_week",
    "max_distance": 0.85,
    "shown": 5,
    "pool": 40,
    "min_events": 3,
    "min_total": 5,
    "per_place": 1,
    "per_title": 1,
    "per_day": 2,
    "balance_days": True,
    "min_per_day": 0,
    "per_category": None,
    "cooldown_selections": 20,
    "post_limit": themes.DEFAULT_POST_LIMIT,
    # detailed | compact | by_day | prose
    "layout": "detailed",
    # Extra events named as one-liners after the described ones.
    "tail": 0,
    "tail_label": "",
    # "button" costs no characters: Telegram counts only the message text.
    "footer_style": "link",
    # "picker" = one "⭐ Сохранить в избранное" button → bot `?start=pick-<selection
    "event_buttons": "none",
    # plain | rich (Bot API 10.1: photos inside the text, 32768-byte ceiling)
    "format": "plain",
    "rich_limit": themes_rich.DEFAULT_RICH_LIMIT,
    "max_photos": themes_rich.DEFAULT_MAX_PHOTOS,
    # collage | each | none
    "photos": "collage",
    "picks_label": "\u0421\u043e\u0432\u0435\u0442\u0443\u044e \u0441\u0445\u043e\u0434\u0438\u0442\u044c:",
    # 0 = derive from the remaining budget.
    "comment_chars": 0,
    "intro_chars": 260,
    "lead_line": False,
    "paragraph_max": 320,
    # feed = scored/diversified, no embedding. semantic = embedding match.
    "selection": "semantic",
    "require_start_in_window": True,
    "max_duration_days": 0,
    "exclude_category_ids": [],
    "must_contain": [],
    "location": "",
    "location_scope": "venue",
    # Publication weekdays: [3, 4] / "3-4" / "0,2,4" / None = any.
    "weekdays": None,
    "season": None,
    "min_lead_days": 1,
    # filter = live web-app list (no bot handler). selection = frozen pool.
    "footer_link": "filter",
    "footer_label": "",
    "emoji": "\u2728",
    "title_dates": True,
    "category_ids": None,
    "price_max": None,
    "free_only": False,
    "repeat_min": 4,
    "repeat_lookback_days": 180,
    "prepare_in_post": 8,
}


def _theme_params(filter_set):
    """Merge a filter set's stored params over the defaults."""
    raw = filter_set.get("filter_params")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            log.warning(
                f"Theme {filter_set.get('id')}: filter_params is not valid JSON, using defaults"
            )
            raw = {}
    params = dict(DEFAULT_THEME_PARAMS)
    params.update(raw or {})
    # A broad digest may be short rather than padded with low-interest items.
    # Keep stricter existing minima for narrow thematic selections.
    if str(params.get("selection") or "semantic").lower() == "feed":
        params["min_events"] = min(int(params["min_events"]), 3)
        params["min_total"] = min(int(params.get("min_total") or 0), 3)
    if not params["semantic_query"]:
        params["semantic_query"] = (
            filter_set.get("description") or filter_set.get("name") or ""
        ).strip()
    return params


_NEXT_DAYS_RE = re.compile(r"^next_(\d{1,2})_days$")

WEEKEND_RANGES = frozenset({"this_weekend", "next_weekend"})

# Thursday and Friday: the weekend is being planned. Mon=0 … Sun=6.
WEEKEND_PLANNING_WEEKDAYS = frozenset({3, 4})


def is_weekend_theme(filter_set):
    """True if the theme's date window targets the weekend."""
    return _theme_params(filter_set)["range"] in WEEKEND_RANGES


def parse_weekdays(value):
    """Weekday restriction -> frozenset of 0..6 (Mon=0), or None for "any day".

    Accepts a list (``[3, 4]``), a range (``"3-4"``), a comma list (``"0,2,4"``)
    and ``"*"``/``None``/``""`` for no restriction. Pure — unit-tested.
    """
    if value is None or value == "" or value == "*":
        return None
    if isinstance(value, int):
        value = [value]
    if isinstance(value, str):
        parts = []
        for chunk in value.replace(" ", "").split(","):
            if not chunk:
                continue
            if "-" in chunk[1:]:
                lo, _, hi = chunk.partition("-")
                parts.extend(range(int(lo), int(hi) + 1))
            else:
                parts.append(int(chunk))
        value = parts
    days = frozenset(int(d) % 7 for d in value)
    return days or None


def theme_weekdays(filter_set):
    """Days a theme may be published on, or None for any day.

    A weekend theme defaults to Thursday/Friday: a digest of the coming weekend
    is planning material, and on Tuesday it is four days early. An explicit
    ``weekdays`` in the theme's params overrides that.
    """
    params = _theme_params(filter_set)
    explicit = parse_weekdays(params.get("weekdays"))
    if explicit is not None:
        return explicit
    if params["range"] in WEEKEND_RANGES:
        return WEEKEND_PLANNING_WEEKDAYS
    return None


def runs_on_weekday(filter_set, weekday):
    """True if the theme is allowed to be published on ``weekday``."""
    days = theme_weekdays(filter_set)
    return days is None or weekday in days


def runs_at_hour(filter_set, hour):
    """True if the slot hour is not before the theme's ``min_hour``."""
    min_hour = _theme_params(filter_set).get("min_hour")
    return min_hour is None or hour is None or hour >= int(min_hour)


def slot_after_last_event(
    day, last_event_at, offset_hours, fallback, latest, tzinfo
):
    """Publication time for ``day``: the day's last event post plus a gap.

    Individual events still post directly to the channel on their own schedule
    (four weekday slots, three at weekends), so a digest dropped into the middle
    of that stream competes with it. Landing after the day's last event keeps one
    themed post per day out of the way, and it tracks the real schedule — the
    last slot isn't the same every day.

    ``latest`` caps the result inside the same evening: a late last event must not
    push the digest past midnight (or into the small hours of the next day).
    ``fallback`` is used when the day has no event posts at all — a quiet day
    still gets its digest.

    Pure — unit-tested.
    """
    if last_event_at is None:
        return datetime.combine(day, fallback, tzinfo=tzinfo)

    local = last_event_at.astimezone(tzinfo)
    slot = local + timedelta(hours=offset_hours)

    cap = datetime.combine(day, latest, tzinfo=tzinfo)
    if slot > cap:
        return cap
    return slot


def planning_slots(now, days_ahead, resolve_time, lead_minutes=5, max_days=14):
    """The next ``days_ahead`` publication datetimes, skipping slots already past."""
    slots = []
    day = now.date()
    cutoff = now + timedelta(minutes=lead_minutes)
    wanted = max(0, int(days_ahead))
    for _ in range(max_days):
        if len(slots) >= wanted:
            break
        slot = resolve_time(day)
        if slot is not None and slot > cutoff:
            slots.append(slot)
        day += timedelta(days=1)
    return slots


def slots_on_day(slots, day, tzinfo):
    """Aware datetimes of the ``(start_wd, end_wd, time)`` slots that run on ``day``.

    Same rule as Django's ``next_slot``: ``start_weekday <= weekday <= end_weekday``.
    """
    weekday = day.weekday()
    return sorted(
        datetime.combine(day, slot_time, tzinfo=tzinfo)
        for start, end, slot_time in slots or ()
        if start <= weekday <= end
    )


def digest_slot_plan(now, days_ahead, slots, lead_minutes=5, max_days=14):
    """Every digest slot of the next ``days_ahead`` days that still has one ahead.

    A day with two digest slots yields two entries — that is how two digests a day
    get planned. Days with no (remaining) slot are skipped, not counted. Pure.
    """
    plan, days_taken = [], 0
    day = now.date()
    cutoff = now + timedelta(minutes=lead_minutes)
    for _ in range(max_days):
        if days_taken >= int(days_ahead):
            break
        todays = [t for t in slots_on_day(slots, day, now.tzinfo) if t > cutoff]
        if todays:
            plan.extend(todays)
            days_taken += 1
        day += timedelta(days=1)
    return plan


def slots_per_weekday(slots):
    """How many slots run on each weekday, Mon..Sun, as a list of 7."""
    return [
        sum(1 for start, end, _ in slots or () if start <= weekday <= end)
        for weekday in range(7)
    ]


SLOT_MATCH_MINUTES = 30


def slot_is_taken(slot, scheduled_times, match_minutes=SLOT_MATCH_MINUTES):
    """True if an unposted schedule already sits within ``match_minutes`` of ``slot``."""
    window = timedelta(minutes=match_minutes)
    return any(abs(t - slot) <= window for t in scheduled_times if t is not None)


PIN_WINDOW = timedelta(hours=6)


def pin_moment(pin_cfg, now):
    """This week's pin moment for ``{"weekday": 4, "time": "10:00"}``, or None."""
    if not isinstance(pin_cfg, dict) or pin_cfg.get("weekday") is None:
        return None
    try:
        weekday = int(pin_cfg["weekday"]) % 7
        hour, minute = (int(x) for x in str(pin_cfg.get("time") or "10:00").split(":")[:2])
    except (TypeError, ValueError):
        return None
    day = now.date() - timedelta(days=now.weekday()) + timedelta(days=weekday)
    return datetime.combine(day, dt_time(hour, minute), tzinfo=now.tzinfo)


def pin_is_due(pin_cfg, now, window=PIN_WINDOW):
    """True inside ``[pin moment, pin moment + window)`` of the current week."""
    moment = pin_moment(pin_cfg, now)
    return moment is not None and moment <= now < moment + window


POLL_DELAY_MINUTES = 25
_POLL_QUESTIONS = {
    "this_weekend": "Куда идёте на выходных?",
    "next_weekend": "Куда идёте на выходных?",
    "this_week": "Куда идёте на неделе?",
    "next_week": "Куда идёте на неделе?",
}


def poll_config(params):
    """The theme's ``poll`` (``true`` or a dict of overrides) normalized, or None."""
    raw = (params or {}).get("poll")
    if not raw:
        return None
    cfg = raw if isinstance(raw, dict) else {}
    question = cfg.get("question") or _POLL_QUESTIONS.get(
        params.get("range"), themes.POLL_DEFAULT_QUESTION
    )
    try:
        delay = max(0, int(cfg.get("delay_minutes", POLL_DELAY_MINUTES)))
        options = int(cfg.get("options", 5))
    except (TypeError, ValueError):
        delay, options = POLL_DELAY_MINUTES, 5
    return {
        "question": str(question)[:300],
        "options": options,
        "other": cfg.get("other", themes.POLL_DEFAULT_OTHER),
        "delay_minutes": delay,
        "multiple": bool(cfg.get("multiple", True)),
    }


def _season_day(value, year):
    """``"10-31"`` (every year) or ``"2027-03-14"`` (one date) → ``date``."""
    text = str(value).strip()
    if len(text) == 5:
        return datetime.strptime(f"{year}-{text}", "%Y-%m-%d").date()
    return datetime.strptime(text, "%Y-%m-%d").date()


def parse_season(value):
    """``season`` param → list of ``(from, to)`` string pairs, ``[]`` = all year.

    ``{"from": "10-20", "to": "10-31"}`` repeats every year (and may wrap over
    New Year: ``"12-20"``–``"01-08"``). Holidays that move — Масленица, Ночь
    музеев — take full dates, one window per year: a list of such dicts.
    """
    if not value:
        return []
    windows = value if isinstance(value, list) else [value]
    return [
        (w["from"], w["to"]) for w in windows
        if isinstance(w, dict) and w.get("from") and w.get("to")
    ]


def in_season(filter_set, day):
    """True if the theme may run on ``day``: no ``season`` or ``day`` inside one.

    A broken window is logged and treated as out of season — a holiday theme
    must not leak into the regular rotation because of a typo.
    """
    windows = parse_season(_theme_params(filter_set).get("season"))
    if not windows:
        return True
    for start, end in windows:
        try:
            if len(str(start).strip()) == 5:
                # Annual window: try this year's and, for a wrap, last year's start.
                for year in (day.year, day.year - 1):
                    lo, hi = _season_day(start, year), _season_day(end, year)
                    if hi < lo:
                        hi = _season_day(end, year + 1)
                    if lo <= day <= hi:
                        return True
            elif _season_day(start, day.year) <= day <= _season_day(end, day.year):
                return True
        except (ValueError, TypeError):
            log.warning(
                f"Theme {filter_set.get('id')}: bad season window {start!r}–{end!r}"
            )
    return False


def is_seasonal(filter_set):
    return bool(parse_season(_theme_params(filter_set).get("season")))


def has_window(filter_set, day):
    """False when the theme's date window is empty for a post on ``day``.

    ``range: this_week`` on a Sunday with ``min_lead_days=1`` starts on Monday and
    ends on Sunday — nothing to show. Such themes used to be picked anyway and
    burn a planner attempt each on ``not_enough_events``.
    """
    date_from, date_to = window_for(_theme_params(filter_set), day)
    return not (date_from and date_to and date_from > date_to)


#: An in-season theme is pushed ahead of the rotation until it has run, then
#: waits this many digests before it is pushed again.
SEASON_REPEAT_AFTER = 7


def pick_theme(
    filter_sets, recent_filter_ids, weekday=None, exclude_ids=(), day=None, hour=None
):
    """Least-recently-posted active theme."""
    if not filter_sets:
        return None

    # Hard filters first: a day-restricted theme cannot run on another day, a
    # seasonal one sleeps outside its dates (it stays is_active in Django).
    eligible = [
        fs for fs in filter_sets
        if (weekday is None or runs_on_weekday(fs, weekday))
        and runs_at_hour(fs, hour)
        and (day is None or in_season(fs, day))
        and (day is None or has_window(fs, day))
    ]
    if not eligible:
        return None

    excluded = set(exclude_ids or ())
    fresh = [fs for fs in eligible if fs["id"] not in excluded]

    candidates = fresh or eligible
    if weekday in WEEKEND_PLANNING_WEEKDAYS:
        weekend = [fs for fs in fresh if is_weekend_theme(fs)]
        if weekend:
            candidates = weekend

    preferred = [fs for fs in fresh if _theme_params(fs).get("preferred")]
    if preferred:
        candidates = preferred

    # A holiday window is short: without a push, least-recently-posted rotation
    # can let it pass without a single post. Wins over the weekend preference.
    if day is not None:
        recent = list(recent_filter_ids or [])
        seasonal = [
            fs for fs in fresh
            if is_seasonal(fs)
            and fs["id"] not in recent[: int(
                _theme_params(fs).get("season_repeat_after") or SEASON_REPEAT_AFTER
            )]
        ]
        if seasonal:
            candidates = seasonal

    def staleness(fs):
        try:
            return recent_filter_ids.index(fs["id"])
        except ValueError:
            return len(recent_filter_ids) + fs["id"] % 1000

    return max(candidates, key=staleness)


def _parse_dt(value):
    """ISO string (as returned by the vector search) → MSK datetime."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(MSK_TZ)
    return value


def _event_image_url(event):
    """First downloadable image URL of an event, or ``""``."""
    for value in (event.get("image_upload"), event.get("image")):
        if isinstance(value, str) and value.startswith("http"):
            return value
    return ""


def _normalize_event_dates(events):
    """Event dates → MSK datetimes, which every ordering/render helper expects."""
    for event in events:
        event["from_date"] = _parse_dt(event.get("from_date"))
        event["to_date"] = _parse_dt(event.get("to_date"))
    return events


def _day_bounds(date_from, date_to):
    """Whole-day MSK bounds for a (date, date) pair, matching semantic search."""
    dt_from = (
        datetime.combine(date_from, datetime.min.time(), tzinfo=MSK_TZ)
        if date_from
        else None
    )
    dt_to = (
        datetime.combine(date_to, datetime.max.time(), tzinfo=MSK_TZ)
        if date_to
        else None
    )
    return dt_from, dt_to


def window_for(params, target_date):
    """Event date window for a theme published on ``target_date``.

    ``min_lead_days`` pushes the start forward: a digest that goes out in the
    evening must not list a lecture that started at 15:00 the same day, so by
    default the window opens tomorrow.
    """
    raw_range = str(params["range"]).lower()

    horizon = _NEXT_DAYS_RE.match(raw_range)
    if horizon:
        date_from = target_date
        date_to = target_date + timedelta(days=int(horizon.group(1)))
    else:
        date_from, date_to = _resolve_relative_range(raw_range, target_date)

    if params.get("weekdays_only") and date_to is not None:
        friday = date_to - timedelta(days=(date_to.weekday() - 4) % 7)
        date_to = min(date_to, friday)

    lead = int(params.get("min_lead_days") or 0)
    if lead > 0:
        earliest = target_date + timedelta(days=lead)
        if date_from is None or date_from < earliest:
            date_from = earliest
    if date_from is not None and date_to is not None and date_from > date_to:
        log.info(
            f"Theme window for {target_date} is empty: min_lead_days={lead} "
            f"pushes the start past {date_to}"
        )
    return date_from, date_to


def _seasonal_theme_title(filter_set, params, target_date):
    """A date-scoped title override; the filter ID/window and recurrence are unchanged."""
    override = params.get("seasonal_title")
    if not isinstance(override, dict) or not str(override.get("name") or "").strip():
        return filter_set
    try:
        first = datetime.fromisoformat(override["from"]).date()
        last = datetime.fromisoformat(override["to"]).date()
    except (KeyError, TypeError, ValueError):
        return filter_set
    date_from, date_to = window_for(params, target_date)
    if date_from and date_to and first <= date_from <= date_to <= last:
        return {**filter_set, "name": str(override["name"]).strip()}
    return filter_set


def _pick_shown(pool, params):
    """The events the post will describe, spread across the days in the window."""
    limit = int(params["shown"])
    if not params.get("balance_days", True):
        return pool[:limit]
    return themes.balance_by_day(pool, limit, params.get("min_per_day") or 0)


_PREP_FIELDS = (
    "title", "prepared_text", "price", "price_int", "category",
    "main_category_id", "image", "image_upload", "is_ready",
    "from_date", "to_date", "address", "source_address", "place_id", "url", "ticket_url",
)


def _prepare_named_events(shown, tail, params):
    """AI-prepare the unprepared events the post names; drop those the AI rejects."""
    cap = int(params.get("prepare_in_post") or 0)
    named = list(shown) + list(tail)
    if cap <= 0 or not named:
        return shown, tail
    try:
        rows = dsn_crud.get_unprepared_events_by_ids([e["id"] for e in named])
    except Exception as e:
        log.warning(f"Digest prep skipped: {e}")
        return shown, tail
    order = {e["id"]: i for i, e in enumerate(named)}
    rows = sorted(rows, key=lambda r: order.get(r["id"], 0))[:cap]
    if not rows:
        return shown, tail

    from .. import celery_tasks  # circular: celery_tasks imports this module

    rejected, prepared = set(), set()
    for row in rows:
        try:
            data = celery_tasks.ai_update_event.run(row, task="api", verify_source=True)
            result = celery_tasks.update_event(data, row["id"]) or {}
        except Exception as e:
            log.warning(f"Digest prep failed for event {row['id']}: {e}")
            rejected.add(row["id"])
            continue
        if ("rejected" in str(result.get("message", ""))
                or result.get("message") in ("source_conflict", "conflict_write_skipped")
                or not result.get("event_id")):
            rejected.add(row["id"])
        else:
            prepared.add(row["id"])
    log.info(f"Digest prep: {len(prepared)} prepared, {len(rejected)} rejected of {len(rows)}")

    if prepared:
        fresh = {
            r["id"]: r for r in dsn_crud.get_unprepared_events_by_ids(prepared, only_unprepared=False)
        }
        for event in named:
            latest = fresh.get(event["id"])
            if latest is None:
                if event["id"] in prepared:
                    rejected.add(event["id"])
                continue
            old_place = event.get("place_id")
            event.pop("source_address", None)
            for key in _PREP_FIELDS:
                if key in latest:
                    event[key] = latest[key]
            if event.get("place_id") != old_place:
                event.pop("place", None)
            for key in ("from_date", "to_date"):
                if key in latest:
                    event[key] = _parse_dt(event.get(key))
    wanted = {int(c) for c in params.get("category_ids") or []}
    unwanted = {int(c) for c in params.get("exclude_category_ids") or []}

    def fits(event):
        if event["id"] in rejected:
            return False
        if event["id"] not in prepared:
            return True
        category = event.get("main_category_id")
        if category is None:
            return True
        return not (wanted and category not in wanted) and category not in unwanted

    dropped = [e["id"] for e in named if e["id"] in prepared and not fits(e)]
    if dropped:
        log.info(f"Digest prep: category no longer fits the theme, dropped {dropped}")
    return [e for e in shown if fits(e)], [e for e in tail if fits(e)]


def _enough_events(shown, tail, params):
    """Both thresholds: described events and everything the post names."""
    total = len(shown) + len(tail)
    return len(shown) >= int(params["min_events"]) and total >= int(params.get("min_total") or 0)


def _repeats_last(pool, params):
    """``(pool, fresh, repeats)`` with recurring formats moved to the end."""
    min_repeats = int(params.get("repeat_min") or 0)
    if min_repeats <= 0 or not pool:
        return pool, pool, []
    try:
        past = dsn_crud.get_past_titles(int(params.get("repeat_lookback_days") or 180))
    except Exception as e:
        log.warning(f"Repeat check skipped: {e}")
        return pool, pool, []
    counts = themes.repeat_counts(pool, past)
    fresh, repeats = themes.fresh_first(pool, counts, min_repeats)
    if repeats:
        log.info(
            "Recurring formats moved last: "
            + ", ".join(f"{e.get('id')}×{counts.get(e.get('id'))}" for e in repeats)
        )
    return fresh + repeats, fresh, repeats


def _pick_shown_fresh(pool, params):
    """``(shown, pool)``: describe fresh events, recurring ones only to fill up."""
    pool, fresh, repeats = _repeats_last(pool, params)
    shown = _pick_shown(fresh, params)
    missing = int(params["shown"]) - len(shown)
    if missing > 0 and repeats:
        shown = list(shown) + repeats[:missing]
    return shown, pool


def _apply_window_rules(candidates, params, date_from, date_to):
    """Trim candidates to what actually *happens* in the window."""
    candidates = themes.drop_categories(candidates, params.get("exclude_category_ids"))
    candidates = themes.keep_containing(candidates, params.get("must_contain"))
    if params.get("require_start_in_window"):
        candidates = themes.keep_starting_within(candidates, date_from, date_to)
    if params.get("weekdays_only"):
        candidates = themes.keep_weekday_starts(candidates)
    return themes.drop_long_runners(candidates, params.get("max_duration_days"))


def select_feed_events(params, *, recent_ids=None, today=None, blocked_places=None):
    """Pick events for a broad window from the scored, diversified feed."""
    today = today or datetime.now(MSK_TZ).date()
    date_from, date_to = window_for(params, today)
    dt_from, dt_to = _day_bounds(date_from, date_to)

    request = EventRequestParameters(
        date_from=dt_from or datetime.now(MSK_TZ),
        date_to=dt_to,
        category=params.get("category_ids") or None,
        place=_resolve_place_ids(params),
        price_max=params.get("price_max"),
        limit=int(params["pool"]),
    )
    found = dsn_crud.get_diverse_event_feed(
        request,
        per_category=params.get("per_category"),
        per_day=params.get("per_day"),
    )
    candidates = _normalize_event_dates(found["events"])

    candidates = _apply_window_rules(candidates, params, date_from, date_to)
    candidates = themes.drop_recent(candidates, recent_ids or ())
    candidates = themes.drop_places(candidates, blocked_places)
    candidates = themes.cap_per_place(candidates, params.get("per_place"))
    candidates = themes.cap_per_title(candidates, params.get("per_title"))

    return _pick_shown_fresh(candidates, params)


def _resolve_place_ids(params):
    """Place ids for the theme's ``location``, or None when it has none.

    Degrades to None (no place filter) rather than to an empty list: an empty
    list would filter everything out and silently produce an empty theme.
    """
    phrase = (params.get("location") or "").strip()
    if not phrase:
        return None
    try:
        ids = dsn_crud.resolve_location_place_ids(
            phrase,
            scope=str(params.get("location_scope") or "venue"),
            adjacency=getattr(settings, "metro_adjacency", {}),
        )
    except Exception as e:
        log.warning(f"Theme location {phrase!r} could not be resolved: {e}")
        return None
    if not ids:
        log.info(f"Theme location {phrase!r} matched no places; using text match only")
        return None
    return ids


def select_theme_events(params, *, recent_ids=None, today=None, blocked_places=None):
    """Run the theme's semantic query and reduce it to a pool and a shown set."""
    today = today or datetime.now(MSK_TZ).date()
    date_from, date_to = window_for(params, today)
    dt_from, dt_to = _day_bounds(date_from, date_to)

    vector = EmbeddingClient().embed_batch([params["semantic_query"]])[0]

    found = dsn_crud.search_events_by_embedding(
        vector,
        current_embedding_model_label(),
        date_from=dt_from,
        date_to=dt_to,
        category_ids=params.get("category_ids"),
        price_max=params.get("price_max"),
        free_only=bool(params.get("free_only")),
        limit=int(params["pool"]),
        max_distance=params.get("max_distance"),
        place_ids=_resolve_place_ids(params),
        location_text=(params.get("location") or "").strip() or None,
        rerank=True,
    )
    candidates = _normalize_event_dates(found["events"])

    candidates = _apply_window_rules(candidates, params, date_from, date_to)
    candidates = themes.drop_recent(candidates, recent_ids or ())
    candidates = themes.drop_places(candidates, blocked_places)
    candidates = themes.cap_per_place(candidates, params.get("per_place"))
    candidates = themes.cap_per_title(candidates, params.get("per_title"))

    # `_diverse_order`, not `select_diverse_events`: the latter re-sorts its
    # slice by score, throwing away the theme's own ranking.
    pool = dsn_crud._diverse_order(
        candidates,
        per_category=params.get("per_category"),
        per_day=params.get("per_day"),
    )
    return _pick_shown_fresh(pool, params)


# --- AI comments ------------------------------------------------------------

def _event_payload(events):
    """What the model is told about each event. Internal fields stay out."""
    return [
        {
            "id": e.get("id"),
            "title": e.get("title"),
            "when": themes.fmt_compact_date(e.get("from_date"), e.get("to_date")),
            "place": themes.event_place_name(e, max_chars=None),
            "price": themes.fmt_price(e),
            "description": description,
            **({"thin": True} if themes.is_thin_description(description, e.get("title")) else {}),
        }
        for e, description in (
            (e, themes.shorten((e.get("prepared_text") or e.get("full_text") or "").strip(), 600))
            for e in events
        )
    ]


def _review_theme_pool(filter_set, params, pool, verify_named=False):
    """Review the full pool, or verify the final named shortlist against sources."""
    cfg = settings.content_generator or {}
    enabled = params.get(
        "review_enabled", cfg.get("theme_review_enabled", city_context.current_city() == "spb")
    )
    if not enabled or not pool:
        return pool

    candidates = [
        {
            "ref": i,
            "title": e.get("title") or "",
            "description": themes.shorten(
                (e.get("prepared_text") or e.get("full_text") or "").strip(), 600
            ),
            "source_description": themes.shorten((e.get("full_text") or "").strip(), 1400),
        }
        for i, e in enumerate(pool, 1)
    ]
    source_budget = len(pool) if verify_named else 2
    source_count = 0
    for event, candidate in zip(pool, candidates):
        candidate.update(
            address=event.get("source_address") or event.get("address") or themes.event_place_name(event),
            place=themes.event_place_name(event),
            dates=themes.fmt_compact_date(event.get("from_date"), event.get("to_date")),
            starts_at=event.get("from_date"),
            ends_at=event.get("to_date"),
            price=event.get("price"),
        )
        url = event.get("url") or ""
        host = editorial_source_host(url)
        if verify_named and event.get("source") == "telegram":
            # The collected organizer post is already source evidence. Do not re-fetch it.
            excerpt = telegram_plain_text(event.get("full_text"))[:3500]
        elif source_budget and host and (verify_named or host != "afisha.yandex.ru"
                                        or (event.get("price_int") or 0) >= 10000):
            source_budget -= 1
            excerpt = editorial_source_excerpt(url)
        else:
            excerpt = ""
        if excerpt:
            candidate["source_page"] = excerpt
            source_count += 1
    if verify_named and not source_count:
        log.info("Digest final fact review: no accessible source excerpts")
        return pool
    broad = str(params.get("selection") or "semantic").lower() == "feed"
    prompt = theme_prompts.review_contract(
        filter_set["name"], params.get("semantic_query") or "", candidates,
        broad=broad, extra_rules=params.get("review_rules") or "",
        editorial_checks=True, fact_only=verify_named,
    )
    started = monotonic()
    try:
        with prompt_context("digest_fact_review" if verify_named else "digest_review"):
            raw = AIHelper(cfg.get("ai_model_name"), task="digest").generate_text(
                "Ты редактор афиши. Отвечай только JSON.", prompt,
                max_tokens=5000, require_complete=True,
            )
        text = (raw or "").strip()
        if text.startswith("```") and "\n" in text:
            text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        rows = json.loads(text)["events"]
        if not isinstance(rows, list) or len(rows) != len(pool):
            raise ValueError("review did not cover the pool")
        verdicts, priorities = {}, {}
        for row in rows:
            ref = row["ref"]
            fit = row["fit"]
            if type(ref) is not int or ref < 1 or ref > len(pool) or ref in verdicts:
                raise ValueError("invalid or duplicate review ref")
            if fit not in ("yes", "no", "unsure"):
                raise ValueError("invalid review verdict")
            # A final rejection requires actual source evidence, not an AI
            # assumption based on the stored listing's description.
            if verify_named and not candidates[ref - 1].get("source_page"):
                fit = "unsure"
            verdicts[ref] = fit
            row["fit"] = fit
            priority = row.get("priority", "normal")
            priorities[ref] = priority if priority in ("high", "normal", "low") else "normal"
        if len(verdicts) != len(pool):
            raise ValueError("review did not cover the pool")
    except Exception as exc:
        log.warning("Theme review failed for %r: %s", filter_set.get("name"), exc)
        return None

    if verify_named:
        ordered = [event for i, event in enumerate(pool, 1) if verdicts[i] != "no"]
        log.info("Digest final fact review: %s/%s sources available", source_count, len(pool))
    elif broad:
        # Keep the editor's model order within each tier. Low-interest items
        # remain in the main API, not in the featured digest's filler.
        ordered = [pool[row["ref"] - 1] for priority in ("high", "normal")
                   for row in rows if row["fit"] != "no"
                   and priorities[row["ref"]] == priority]
    else:
        ordered = [
            event for fit in ("yes", "unsure") for priority in ("high", "normal")
            for i, event in enumerate(pool, 1)
            if verdicts[i] == fit and priorities[i] == priority
        ]
    if not verify_named:
        log.info("Theme editorial priorities: %s",
                 {p: list(priorities.values()).count(p) for p in ("high", "normal", "low")})
    counts = {fit: list(verdicts.values()).count(fit) for fit in ("yes", "no", "unsure")}
    rejected = [pool[i - 1].get("id") for i, fit in verdicts.items() if fit == "no"]
    log.info(
        "Theme review %r counts=%s rejected_ids=%s seconds=%.1f",
        filter_set.get("name"), counts, rejected, monotonic() - started,
    )
    return ordered


_SALVAGE_COMMENT_RE = re.compile(
    r'\{\s*"id"\s*:\s*(\d+)\s*,\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}'
)
_SALVAGE_INTRO_RE = re.compile(r'"intro"\s*:\s*"((?:[^"\\]|\\.)*)"')
_SALVAGE_TEXT_RE = re.compile(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _salvage_ai_json(text):
    """Recover whole entries from a reply that is valid JSON only up to a point."""
    comments = []
    for match in _SALVAGE_COMMENT_RE.finditer(text):
        try:
            comments.append(
                {"id": int(match.group(1)), "text": json.loads(f'"{match.group(2)}"')}
            )
        except (ValueError, json.JSONDecodeError):
            continue

    intro_match = _SALVAGE_INTRO_RE.search(text)
    intro = ""
    if intro_match:
        try:
            intro = json.loads(f'"{intro_match.group(1)}"')
        except (ValueError, json.JSONDecodeError):
            intro = ""

    prose = ""
    prose_match = _SALVAGE_TEXT_RE.search(text)
    if prose_match and not comments:
        try:
            prose = json.loads(f'"{prose_match.group(1)}"')
        except (ValueError, json.JSONDecodeError):
            prose = ""
    return {"intro": intro, "comments": comments, "text": prose}


def _parse_ai_json(raw):
    """Extract the JSON object from a model reply, tolerating fences and cut-offs."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        text = text.rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start : end + 1]
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            pass

    salvaged = _salvage_ai_json(text)
    if salvaged["comments"] or salvaged["intro"] or salvaged["text"]:
        log.warning(
            f"Theme post: AI reply was not valid JSON, salvaged "
            f"{len(salvaged['comments'])} comment(s)"
        )
        return salvaged

    log.warning("Theme post: could not parse AI JSON reply")
    return {}


def _ask_ai(prompt_body, system_message):
    """One call to the configured model — ``""`` on any failure."""
    model_name = (settings.content_generator or {}).get("ai_model_name")
    try:
        return AIHelper(model_name, task="digest").generate_text(
            system_message,
            prompt_body,
            temperature=0.7,
            # Reasoning models spend output tokens before emitting anything:
            # at 1500 Gemini hit finish_reason=length and returned broken JSON.
            max_tokens=4000,
        )
    except Exception as e:
        log.error(f"Theme post: AI call failed, rendering without: {e}")
        return ""


#: The intro now names 2–3 picks with a detail each; 260 chars fit barely one.
INTRO_MIN_CHARS = 380


def _blocked_places(params):
    """Places no digest describes: ``content_generator.exclude_place_ids``."""
    return {
        int(p) for p in ((settings.content_generator or {}).get("exclude_place_ids") or [])
    }


def _prompts(params, sources):
    """``(system, editorial)`` for a digest: shared params + the theme's own rules."""
    system, editorial = theme_prompts.resolve_prompts(DSNParameters(), sources=sources)
    return system, theme_prompts.with_theme_rules(editorial, (params or {}).get("prompt_extra"))


def _intro_max(params):
    """Character target for the intro: the theme's ``intro_chars``, at least 380."""
    return max(int((params or {}).get("intro_chars") or 0), INTRO_MIN_CHARS)


def _compose_intro(ai_intro, params, events):
    """Code-written lead line + the AI's "where to go" sentences."""
    events = list(events)
    if ai_intro and not (events and themes.mentioned_events(ai_intro, events)):
        log.warning(f"Theme post: intro names no event from the post, dropped: {ai_intro!r}")
        ai_intro = ""
    # A free-only theme says "бесплатно" in its title already.
    lead = (
        themes.lead_line(events, mention_free=not params.get("free_only"))
        if params.get("lead_line") else ""
    )
    return " ".join(p for p in (lead, ai_intro) if p)


def generate_comments(
    theme_title, params, events, comment_max, also=(), context=None, described=True,
):
    """``(intro, {event_id: comment})`` from the AI — empty on any failure."""
    if not events:
        return "", {}

    sources = {}
    system, editorial = _prompts(params, sources)
    with prompt_context("digest_comments", sources):
        raw = _ask_ai(
            editorial
            + theme_prompts.comments_contract(
                theme_title, _event_payload(events), comment_max,
                intro_max=_intro_max(params),
                also=_event_payload(also) if described else also,
                described=described, **(context or {}),
            ),
            system,
        )

    data = _parse_ai_json(raw)
    intro = _compose_intro(
        _clean_intro(data.get("intro"), _intro_max(params)), params,
        [*events, *also],
    )

    comments = {}
    for item in data.get("comments") or []:
        try:
            event_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        text = (item.get("text") or "").strip()
        if text:
            comments[event_id] = text
    return intro, comments


def generate_prose(
    theme_title, params, events, prose_max, paragraph_max=320, also=(), context=None
):
    """``(intro, [paragraph, ...])`` from the AI — empty on any failure."""
    if not events:
        return "", []

    sources = {}
    system, editorial = _prompts(params, sources)
    with prompt_context("digest_prose", sources):
        raw = _ask_ai(
            editorial
            + theme_prompts.prose_contract(
                theme_title, _event_payload(events), prose_max, paragraph_max,
                intro_max=_intro_max(params), also=_event_payload(also), **(context or {}),
            ),
            system,
        )

    data = _parse_ai_json(raw)
    intro = _compose_intro(
        _clean_intro(data.get("intro"), _intro_max(params)), params, [*events, *also]
    )
    paragraphs = [
        str(p).strip() for p in (data.get("paragraphs") or []) if str(p).strip()
    ]
    if not paragraphs and data.get("text"):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", data["text"]) if p.strip()]
    return intro, paragraphs


def generate_intro_only(theme_title, params, events, also=(), context=None):
    """Just the intro, for compact layouts that have no per-event comments."""
    if not events:
        return "", {}

    sources = {}
    system, editorial = _prompts(params, sources)
    with prompt_context("digest_intro", sources):
        raw = _ask_ai(
            editorial
            + theme_prompts.intro_contract(
                theme_title, _event_payload(events),
                intro_max=_intro_max(params), also=also, **(context or {}),
            ),
            system,
        )
    intro = _clean_intro(_parse_ai_json(raw).get("intro"), _intro_max(params))
    return _compose_intro(intro, params, [*events, *also]), {}


# --- Orchestration ----------------------------------------------------------

#: How many latest digests the AI sees so it does not open the same way again.
RECENT_INTROS = 5


def _recent_intros(limit=RECENT_INTROS):
    """Intros of the latest generated digests, newest first — ``[]`` on failure."""
    try:
        contents = crud.get_recent_generated_post_contents(limit)
    except Exception as e:  # noqa: BLE001 — context only, the post must still go out
        log.warning(f"Theme post: failed to read recent intros: {e}")
        return []
    intros = (themes.strip_lead_line(themes.extract_intro(c)) for c in contents)
    return [i for i in intros if i]

def _bot_url():
    """The current city's bot (``city_city.bot_url``), else the shared setting."""
    try:
        from davai_s_nami_bot import city as city_module

        own = city_module.city_value("bot_url")
    except Exception as e:  # noqa: BLE001 — the footer must not break the post
        log.debug(f"Theme post: city bot_url unavailable: {e}")
        own = None
    return own or (settings.content_generator or {}).get("bot_url") or ""


def event_save_buttons(events, max_buttons=5, label_chars=30):
    """One "save to favourites" callback button per event, or ``[]``."""
    return [
        {
            "text": f"⭐ {button_label(event, label_chars)}",
            "callback_data": f"save_event:{event.get('id')}",
        }
        for event in events[:max_buttons]
        if event.get("id")
    ]


_QUOTED_NAME_RE = re.compile(r"«([^»]{2,})»")
_LEADING_JUNK_RE = re.compile(r"^[^\w(«]+")


def button_label(event, label_chars=30):
    """Shortest recognisable name of an event, for a button."""
    title = _LEADING_JUNK_RE.sub("", event.get("title") or "").strip()
    quoted = _QUOTED_NAME_RE.search(title)
    if quoted and len(quoted.group(1)) >= 4:
        title = quoted.group(1)
    return themes.shorten(title, label_chars)


def _bot_selection_url(selection_id):
    """Deep link to the frozen selection in the bot, or "" if not configured."""
    bot_url = _bot_url()
    if not bot_url:
        return ""
    return f"{bot_url.rstrip('/')}?start=sel_{selection_id}"


def _theme_category_filter(params):
    """Category section for the web-app link: only explicit `category_ids`.

    `exclude_category_ids` is deliberately not expanded into "every other
    category": the web app then opens with a dozen category chips selected,
    which reads as a random category filter rather than "the weekend".
    """
    include = [int(c) for c in (params.get("category_ids") or []) if c]
    exclude = {int(c) for c in (params.get("exclude_category_ids") or []) if c}
    return themes.webapp_category_filter([c for c in include if c not in exclude])


_WEBAPP_DATE_ALIASES = {"this_weekend": "date-weekend"}


def _theme_date_filter(params, date_from, date_to):
    alias = _WEBAPP_DATE_ALIASES.get(str(params.get("range") or "").lower())
    return alias or themes.webapp_date_filter(date_from, date_to)


def theme_webapp_url(params, date_from, date_to, selection_id=None):
    """Web-app link: the digest's selection, then the theme's own filters for the list."""
    return themes.webapp_link(
        _bot_url(),
        themes.webapp_selection_filter(selection_id),
        _theme_date_filter(params, date_from, date_to),
        _theme_category_filter(params),
        themes.webapp_price_filter(
            params.get("price_max"), bool(params.get("free_only"))
        ),
        city=themes.webapp_city_filter(
            city_context.current_city(), city_context.DEFAULT_CITY
        ),
    )


def render_rich_post(
    filter_set, params, layout, shown, tail_events, context=None, tail_label="",
    heading=None,
):
    """Build a rich message: ``(markdown, photo_urls, kept_events)``.

    ``title`` goes to the AI (bare theme name), ``heading`` onto the post.
    """
    title, emoji = filter_set["name"], params["emoji"]
    heading = heading or title
    limit = int(params.get("rich_limit") or themes_rich.DEFAULT_RICH_LIMIT)
    max_photos = int(params.get("max_photos") or themes_rich.DEFAULT_MAX_PHOTOS)

    if layout == themes.LAYOUT_PROSE:
        intro, raw_paragraphs = generate_prose(
            title, params, shown, limit, int(params.get("paragraph_max") or 320),
            also=tail_events, context=context,
        )
        paragraphs, photos_by_paragraph, used_ids = (
            themes_rich.render_prose_paragraphs("\n\n".join(raw_paragraphs), shown)
        )
        if paragraphs:
            kept = [e for e in shown if e.get("id") in set(used_ids)]
            body, photos = themes_rich.build_prose(
                heading, emoji, paragraphs, photos_by_paragraph, intro=intro,
                max_photos=max_photos,
                photos_mode=str(params.get("photos") or "each").lower(),
            )
            if str(params.get("photos") or "each").lower() == "collage":
                photos = [url for url in (themes_rich.event_photo_url(e) for e in kept) if url]
        else:
            log.warning("Theme post: empty prose, falling back to the detailed layout")
            layout = themes.LAYOUT_DETAILED

    if layout == themes.LAYOUT_BY_DAY:
        intro, _ = generate_intro_only(
            title, params, shown, also=tail_events, context=context
        )
        body, photos = themes_rich.build_by_day(
            heading, emoji, intro, shown,
            photos_mode=str(params.get("photos") or "collage").lower(),
            max_photos=max_photos,
        )
        kept = list(shown)

    if layout == themes.LAYOUT_BY_CATEGORY:
        # One AI call: the intro, plus a short hint per line when asked for.
        if params.get("line_hints"):
            hint_chars = int(params.get("hint_chars") or 70)
            intro, hints = generate_comments(
                title, params, shown, hint_chars, also=tail_events, context=context,
                described=False,
            )
            # A hint is one thought under a title; the model wrote two sentences.
            hints = {k: themes.first_sentence(v, hint_chars + 30) for k, v in hints.items()}
        else:
            intro, _ = generate_intro_only(
                title, params, shown, also=tail_events, context=context
            )
            hints = {}
        body, photos = themes_rich.build_by_category(
            heading, emoji, intro, shown, hints=hints,
            photos_mode=str(params.get("photos") or "collage").lower(),
            max_photos=max_photos,
        )
        kept = list(shown)

    if layout not in (themes.LAYOUT_PROSE, themes.LAYOUT_BY_DAY, themes.LAYOUT_BY_CATEGORY):
        comment_max = int(params.get("comment_chars") or 0) or min(
            max(int(limit / max(len(shown), 1)) - 90, 60),
            themes.DEFAULT_COMMENT_STEPS[0],
        )
        intro, comments = generate_comments(
            title, params, shown, comment_max, also=tail_events, context=context
        )
        body, photos = themes_rich.build_detailed(
            heading, emoji, intro, shown, comments,
            max_photos=max_photos,
            picks_label=params.get("picks_label") or "",
            photos_mode=str(params.get("photos") or "each").lower(),
        )
        kept = list(shown)

    tail = themes_rich.build_tail(tail_events, tail_label)
    text = themes_rich.join_sections(body, tail)
    return text, photos, kept + list(tail_events)


@capture_prompt_calls()
def build_theme_post(
    filter_set_id=None, dry_run=False, target_date=None, exclude_filter_ids=(),
    slot_hour=None,
):
    """Build (and normally persist) one themed digest post."""
    target_date = target_date or datetime.now(MSK_TZ).date()

    if filter_set_id:
        filter_set = crud.get_filter_set_by_id(filter_set_id)
    else:
        active = crud.get_active_filter_sets(filter_type="semantic")
        if not active:
            return {"status": "no_active_themes"}
        filter_set = pick_theme(
            active,
            crud.get_recent_selection_filter_ids(),
            weekday=target_date.weekday(),
            exclude_ids=exclude_filter_ids,
            day=target_date,
            hour=slot_hour,
        )
        if filter_set is None:
            # Every active theme is restricted to other weekdays or out of season.
            return {"status": "no_theme_for_day", "weekday": target_date.weekday()}

    params = _theme_params(filter_set)
    if not params["semantic_query"]:
        return {"status": "empty_theme", "filter_set_id": filter_set["id"]}
    filter_set = _seasonal_theme_title(filter_set, params, target_date)

    recent_ids = crud.get_recently_used_event_ids(
        last_selections=int(params["cooldown_selections"])
    )
    select = (
        select_feed_events
        if str(params.get("selection") or "semantic").lower() == "feed"
        else select_theme_events
    )
    shown, pool = select(
        params, recent_ids=recent_ids, today=target_date,
        blocked_places=_blocked_places(params),
    )
    if pool:
        blocked = dsn_crud.get_source_conflict_ids([e["id"] for e in pool])
        if blocked:
            pool = [event for event in pool if event["id"] not in blocked]
            shown, pool = _pick_shown_fresh(pool, params)

    reviewed = _review_theme_pool(filter_set, params, pool)
    if reviewed is None:
        return {
            "status": "theme_review_failed",
            "filter_set_id": filter_set["id"],
            "theme": filter_set["name"],
        }
    if reviewed is not pool:
        shown, pool = _pick_shown_fresh(reviewed, params)

    tail_count = max(int(params.get("tail") or 0), 0)
    tail_events = themes.remaining_events(pool, shown, tail_count)
    tail_events = themes.sort_chronologically(tail_events)
    date_from, date_to = window_for(params, target_date)
    before_named = {event["id"] for event in list(shown) + list(tail_events)}
    if _enough_events(shown, tail_events, params) and not dry_run:
        shown, tail_events = _prepare_named_events(shown, tail_events, params)

    # Preparation may change the occurrence or flag a source conflict. Don't render
    # a stale selection or retain a rejected named event in the saved hidden pool.
    def in_window(event):
        start = event.get("from_date")
        end = event.get("to_date") or start
        if not isinstance(start, datetime):
            return True  # legacy previews without dates; selection already filtered
        return not ((date_to and start.date() > date_to)
                    or (date_from and end.date() < date_from))

    shown = _apply_window_rules([e for e in shown if in_window(e)], params, date_from, date_to)
    tail_events = _apply_window_rules([e for e in tail_events if in_window(e)], params, date_from, date_to)
    named = list(shown) + list(tail_events)
    if named and params.get("final_fact_review", True) and any(
        editorial_source_host(event.get("url") or "")
        or event.get("source") == "telegram" for event in named
    ):
        verified = _review_theme_pool(filter_set, params, named, True)
        if verified is None:
            return {"status": "theme_review_failed", "filter_set_id": filter_set["id"],
                    "theme": filter_set["name"]}
        accepted = {event["id"] for event in verified}
        shown = [event for event in shown if event["id"] in accepted]
        tail_events = [event for event in tail_events if event["id"] in accepted]
    rejected = before_named - {event["id"] for event in list(shown) + list(tail_events)}
    if rejected:
        pool = [event for event in pool if event["id"] not in rejected]
    # The cooldown reads what the post names, not the hidden pool.
    params = {**params, "posted_ids": [e["id"] for e in list(shown) + list(tail_events)]}

    # Same window the selection used — the footer link must filter identically.
    context = {
        "period": themes.period_label(params.get("range"), date_from, date_to),
        "recent_intros": _recent_intros(),
    }
    tail_end = max((e["from_date"].date() for e in tail_events
                    if isinstance(e.get("from_date"), datetime)), default=date_to)
    tail_label = params.get("tail_label") or themes.tail_label_for(params.get("range"), tail_end)

    if not _enough_events(shown, tail_events, params):
        log.info(
            f"Theme {filter_set['name']!r}: {len(shown)} described + {len(tail_events)} "
            f"listed (min {params['min_events']} / {params.get('min_total')}), skipping"
        )
        return {
            "status": "not_enough_events",
            "filter_set_id": filter_set["id"],
            "theme": filter_set["name"],
            "found": len(shown) + len(tail_events),
        }

    selection_id = None
    if not dry_run:
        selection = crud.create_event_selection(
            {
                "filter_set_id": filter_set["id"],
                "name": filter_set["name"],
                "status": "draft",
                "generation_settings": json.dumps(
                    {**params, "shown_ids": [e["id"] for e in shown]},
                    ensure_ascii=False,
                    default=str,
                ),
            }
        )
        selection_id = selection["id"]
        crud.add_selected_events(selection, pool)

    # On a dry run there is no selection id, but the footer still has to take
    # its share of the budget or the preview would look roomier than reality.
    footer_label = params.get("footer_label") or DEFAULT_FOOTER_LABEL
    footer_link = str(params.get("footer_link") or "filter").lower()
    if footer_link == "none":
        footer_url, footer = "", ""
    elif footer_link == "selection":
        footer_url = _bot_selection_url(selection_id if selection_id else 0)
        rest = len(pool) - len(shown) - len(tail_events)
        footer = themes.build_footer(footer_url, rest)
        footer_label = themes.footer_label(rest) or footer_label
    else:
        footer_url = theme_webapp_url(params, date_from, date_to, selection_id)
        footer = themes.build_footer(footer_url, label=footer_label)

    # A button costs no characters: Telegram counts the message text only.
    button = None
    if footer_url and str(params.get("footer_style") or "link").lower() == "button":
        button = {"text": footer_label, "url": footer_url}
        footer = ""

    layout = themes.pick_layout(params.get("layout"), target_date)
    if layout == themes.LAYOUT_BY_CATEGORY and str(params.get("format") or "plain").lower() != "rich":
        layout = themes.LAYOUT_BY_DAY  # rubrics are rendered for rich posts only
    heading_from, heading_to = themes.heading_window(
        params.get("range"), date_from, date_to, list(shown) + list(tail_events)
    )
    heading = (
        themes.theme_heading(filter_set["name"], heading_from, heading_to)
        if params.get("title_dates", True) else filter_set["name"]
    )
    header_probe = themes.build_header(params["emoji"], heading, "")
    post_format = str(params.get("format") or "plain").lower()

    if post_format == "rich":
        text, photos, kept = render_rich_post(
            filter_set, params, layout, shown, tail_events,
            context=context, tail_label=tail_label, heading=heading,
        )
        buttons = _post_buttons(button, params, shown, kept, selection_id)
        return _finish_theme_post(
            result_base={
                "status": "ok",
                "filter_set_id": filter_set["id"],
                "theme": filter_set["name"],
                "heading": heading,
                "content": text,
                "buttons": buttons,
                "format": "rich",
                "length": themes_rich.visible_length(text),
                "raw_length": len(text),
                "shown_ids": [e["id"] for e in kept],
                "pool_size": len(pool),
                "event_selection_id": selection_id,
            },
            filter_set=filter_set,
            params=params,
            buttons=buttons,
            media=photos,
            selection_id=selection_id,
            dry_run=dry_run,
        )

    prose = ""
    if layout == themes.LAYOUT_PROSE:
        prose_max = themes.prose_char_budget(
            int(params["post_limit"]), header_probe, footer, len(tail_events)
        )
        prose_intro, raw_paragraphs = generate_prose(
            filter_set["name"], params, shown, max(prose_max, 200),
            int(params.get("paragraph_max") or 320), also=tail_events, context=context,
        )
        prose, _ = themes.render_prose("\n\n".join(raw_paragraphs), shown)
        if not prose:
            log.warning("Theme post: empty prose, falling back to the detailed layout")
            layout = themes.LAYOUT_DETAILED

    if layout == themes.LAYOUT_PROSE:
        intro, comments = prose_intro, {}
    elif layout != themes.LAYOUT_DETAILED:
        intro, comments = generate_intro_only(
            filter_set["name"], params, shown, also=tail_events, context=context
        )
    else:
        comment_max = int(params.get("comment_chars") or 0) or themes.comment_char_budget(
            int(params["post_limit"]),
            header_probe,
            footer,
            len(shown),
            tail_count=len(tail_events),
        )
        intro, comments = generate_comments(
            filter_set["name"], params, shown, max(comment_max, 40),
            also=tail_events, context=context,
        )

    header = themes.build_header(params["emoji"], heading, intro)
    text, kept = themes.assemble_post(
        header,
        [] if layout == themes.LAYOUT_PROSE else shown,
        comments,
        footer,
        limit=int(params["post_limit"]),
        min_events=int(params["min_events"]),
        layout=layout,
        tail_events=tail_events,
        tail_label=tail_label,
        prose=prose,
    )
    if layout == themes.LAYOUT_PROSE:
        # assemble_post cannot know which events the prose named.
        kept = [e for e in shown if themes.is_mentioned(e, text)] + [
            e for e in tail_events if themes.is_mentioned(e, text)
        ]

    collage = None
    if not dry_run:
        image_urls = [url for url in (_event_image_url(e) for e in kept) if url]
        if image_urls:
            try:
                collage = utils.create_collage_and_upload(image_urls)
            except Exception as e:
                log.warning(f"Theme post: collage failed, continuing without: {e}")

    buttons = _post_buttons(button, params, shown, kept, selection_id)
    return _finish_theme_post(
        result_base={
            "status": "ok",
            "filter_set_id": filter_set["id"],
            "theme": filter_set["name"],
            "heading": heading,
            "content": text,
            "buttons": buttons,
            "format": "plain",
            # raw_length is what we actually send; length is what Telegram counts.
            "length": themes.visible_length(text),
            "raw_length": len(text),
            "shown_ids": [e["id"] for e in kept],
            "pool_size": len(pool),
            "event_selection_id": selection_id,
        },
        filter_set=filter_set,
        params=params,
        buttons=buttons,
        media=[collage["url"]] if collage else [],
        selection_id=selection_id,
        dry_run=dry_run,
    )


def _bot_picker_url(selection_id):
    """Deep link to "save from this post" in the bot, or "" if not configured."""
    bot_url = _bot_url()
    if not bot_url:
        return ""
    return f"{bot_url.rstrip('/')}?start=pick-{selection_id}"


def _post_buttons(footer_button, params, shown, kept, selection_id=None):
    """The post's inline keyboard: the "everything else" link plus saving."""
    buttons = [footer_button] if footer_button else []
    mode = str(params.get("event_buttons") or "none").lower()
    if mode == "picker":
        # One row whatever the post size: the bot lists this post's events,
        # each with its own ⭐. A dry run has no selection yet — same as the footer.
        url = _bot_picker_url(selection_id or 0)
        if url:
            buttons.append({"text": params.get("picker_label") or PICKER_LABEL, "url": url})
    elif mode == "save":
        shown_ids = {e.get("id") for e in shown}
        described = [e for e in kept if e.get("id") in shown_ids]
        buttons.extend(event_save_buttons(described))
    return buttons


def _finish_theme_post(
    *, result_base, filter_set, params, buttons, media, selection_id, dry_run
):
    """Persist a built post (draft + media + what it ended up showing)."""
    result = dict(result_base)
    if media:
        result["image"] = media[0]
        result["media"] = media
    if dry_run:
        return result

    post = crud.create_generated_post(
        {
            "title": themes.shorten(result.get("heading") or filter_set["name"], 295),
            "content": result["content"],
            "status": "draft",
            "event_selection_id": selection_id,
            "media_files": json.dumps(media or []),
        }
    )
    result["id"] = post["id"]

    # Posting reads these back from here, so the generated post needs no new column.
    crud.update_event_selection(
        selection_id,
        {
            "generation_settings": json.dumps(
                {
                    **params,
                    "shown_ids": result["shown_ids"],
                    "buttons": buttons,
                    "format": result.get("format", "plain"),
                    "ai_calls": captured_prompt_calls(),
                },
                ensure_ascii=False,
                default=str,
            )
        },
    )
    return result
