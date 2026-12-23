"""Conservative Telegram venue defaults and source-time checks (no DB writes)."""
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit
from datetime import timezone
from zoneinfo import ZoneInfo


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(raw):
    parser = _Text()
    parser.feed(raw or "")
    return " ".join(parser.parts)


def channel_handle(url):
    """Accept only canonical public Telegram message URLs, not invites or redirects."""
    try:
        parsed = urlsplit(url or "")
    except (ValueError, TypeError):
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() != "t.me":
        return None
    match = re.fullmatch(r"/(?:s/)?([a-zA-Z0-9_]+)/[0-9]+/?", parsed.path)
    return match.group(1).lower() if match else None


_CALENDAR = re.compile(r"\b(?:афиша|расписание|программа недели)\b", re.I)
_EXPLICIT_LOCATION = re.compile(
    r"\b(?:где|адрес|место(?: проведения)?)\s*[:—]|"
    r"\b(?:ул\.|улица|проспект|переулок|набережная)\s+|"
    r"\b(?:в|на)\s+(?:баре|клубе|театре|галерее|площадке|музее|парке|центре)\s+",
    re.I,
)


def mapped_place_fallback(index, mapping, url, raw, candidate, candidate_count):
    """Use a city-local configured place only when the existing matcher has no answer.

    A missing address is not evidence that a different explicit address is wrong.
    Reject calendar/multi-event posts and any unresolved explicit location in raw text.
    """
    if candidate_count != 1 or (candidate.get("address") or "").strip():
        return None
    handle = channel_handle(url)
    if not handle:
        return None
    if not isinstance(mapping, dict):
        return None
    normalized = {str(k).lstrip("@").lower(): v for k, v in mapping.items()}
    mapped = normalized.get(handle)
    if type(mapped) is not int or mapped not in index.roots:
        return None
    text = plain_text(raw)
    if not text or _CALENDAR.search(text):
        return None
    explicit = index.match(text, candidate.get("title"))
    if explicit and explicit != mapped:
        return None
    if explicit != mapped and _EXPLICIT_LOCATION.search(text):
        return None
    return mapped


_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля",
    "августа", "сентября", "октября", "ноября", "декабря",
)


def source_has_start(raw, starts_at, tz_name="Europe/Moscow"):
    """Conservative preview eligibility: explicit matching date and clock in source.

    Relative dates, date-only announcements and inferred times stay in manual review.
    Never treat a matching clock on a weekly calendar as proof for a particular act.
    """
    if not starts_at:
        return False
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    local = starts_at.astimezone(ZoneInfo(tz_name))
    text = plain_text(raw).lower()
    if _CALENDAR.search(text):
        return False
    date = (rf"(?<!\d)0?{local.day}\s+{_MONTHS[local.month - 1]}\b|"
            rf"(?<!\d)0?{local.day}[./]0?{local.month}(?!\d)")
    clock = rf"(?<!\d)0?{local.hour}[:.]({local.minute:02d})(?!\d)"
    dates = list(re.finditer(date, text))
    clocks = list(re.finditer(clock, text))
    other_dates = re.findall(
        rf"(?<!\d)\d{{1,2}}\s+(?:{'|'.join(_MONTHS)})\b|"
        r"(?<!\d)\d{1,2}[./]\d{1,2}(?!\d)", text,
    )
    if len(dates) != 1 or len(other_dates) != 1:
        return False
    # Require a reasonably close pair in original text, not just two unrelated facts.
    return any(abs(a.start() - b.start()) <= 100 for a in dates for b in clocks)


def review_ids_from_input(suggested, candidates):
    """Never let an LLM suggest an ID outside the actual reviewed candidates."""
    allowed = {row["id"] for row in candidates}
    return list(dict.fromkeys(i for i in (suggested or []) if type(i) is int and i in allowed))
