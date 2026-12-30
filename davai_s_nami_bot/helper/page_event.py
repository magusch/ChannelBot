"""Pure functions for turning an arbitrary web page into event candidates."""

import datetime
import hashlib
import ipaddress
import json
import re
from html import unescape
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

MSK = ZoneInfo("Europe/Moscow")

_EDITORIAL_SOURCE_HOSTS = {
    "afisha.yandex.ru", "sevcableport.ru", "tatfil.ru", "tatmuseum.ru",
    "kamalteatr.ru", "kazan-kremlin.ru",
}


def editorial_source_host(url: str) -> Optional[str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.hostname in _EDITORIAL_SOURCE_HOSTS:
        return parts.hostname
    return None


# (parser key, pattern over a URL or raw HTML, canonical URL builder)
_KNOWN_EVENT_URLS = [
    (
        "timepad",
        re.compile(r"https?://(?:[\w-]+\.)?timepad\.ru/event/(\d+)"),
        lambda m: f"https://timepad.ru/event/{m.group(1)}/",
    ),
    (
        "ticketscloud",
        re.compile(r"https?://[\w-]+\.ticketscloud\.org/e/[0-9a-f]{24}"),
        lambda m: m.group(0),
    ),
    (
        "radario",
        re.compile(r"https?://(?:www\.)?radario\.ru/events/(\d+)"),
        lambda m: f"https://radario.ru/events/{m.group(1)}",
    ),
    (
        "qtickets",
        re.compile(r"https?://[\w-]+\.qtickets\.events/\d+[\w-]*"),
        lambda m: m.group(0),
    ),
    (
        "kassir",
        re.compile(r"https?://(?!widget\.kassir\.ru/)[\w-]+\.kassir\.ru/[\w-]+/[\w-]+"),
        lambda m: m.group(0),
    ),
    (
        "mts",
        re.compile(
            r"https?://live\.mts\.ru/[\w-]+/announcements/[\w-]+(?:\?eventId=\d+)?"
        ),
        lambda m: m.group(0),
    ),
    (
        "culture",
        re.compile(r"https?://(?:www\.)?culture\.ru/events/\d+[\w/-]*"),
        lambda m: m.group(0),
    ),
    (
        "afisha",
        re.compile(r"https?://(?:www\.)?afisha\.ru/[a-z]+/[\w-]+-\d+/"),
        lambda m: m.group(0),
    ),
    (
        "yandex",
        re.compile(r"https?://afisha\.yandex\.ru/[\w-]+/[\w-]+/[\w-]+"),
        lambda m: m.group(0),
    ),
    (
        "tripster",
        re.compile(r"https?://experience\.tripster\.ru/experience/(\d+)"),
        lambda m: f"https://experience.tripster.ru/experience/{m.group(1)}/",
    ),
    (
        "cfg:manege",
        re.compile(r"https?://(?:www\.)?manege\.spb\.ru(/events/[\w-]+)/?(?=[?#]|$)"),
        lambda m: f"https://manege.spb.ru{m.group(1)}/",
    ),
    (
        "cfg:rosphoto",
        re.compile(r"https?://(?:www\.)?rosphoto\.org(/events/[\w-]+)/?(?=[?#]|$)"),
        lambda m: f"https://rosphoto.org{m.group(1)}/",
    ),
    (
        "cfg:kamal",
        re.compile(r"https?://(?:www\.)?kamalteatr\.ru(/poster/\d+)/?(?=[?#]|$)"),
        lambda m: f"https://kamalteatr.ru{m.group(1)}/",
    ),
    (
        "cfg:thirdplace",
        re.compile(r"https?://(?:www\.)?third\.place(/[\w-]+)/?(?:\?[^#\s]*)?(#[\w-]+)?$"),
        lambda m: f"https://third.place{m.group(1)}{m.group(2) or ''}",
    ),
]

_TIMEPAD_WIDGET = re.compile(r"data-twf2s-event--id=[\"'](\d+)")
_TC_WIDGET = re.compile(
    r"(?:https?:)?//ticketscloud\.(?:com|org)/v1/widgets/"
    r"[^\"'\s<>]*?[?&;]event=([0-9a-f]{24})(?![\w-])"
)
_TC_EVENT_ATTR = re.compile(
    r"""\s(?:data-)?tc-event=["']([0-9a-f]{24})["']"""
)
_KASSIR_WIDGET_LINK = re.compile(r"""https://widget\.kassir\.ru/\?[^"'<>\s]+""")

_DROP_TAGS = [
    "script",
    "style",
    "noscript",
    "svg",
    "header",
    "footer",
    "nav",
    "form",
    "iframe",
    "template",
    "button",
]
_TICKET_WORDS = re.compile(r"билет|ticket|купить|регистрац|записат", re.IGNORECASE)
_PRICE_LINE = re.compile(
    r"\d[\d\s]*(?:₽|руб|р\.)|бесплатн|свободный вход|вход свободный|\bfree\b",
    re.IGNORECASE,
)
_SOCIAL_HOSTS = (
    "vk.com",
    "t.me",
    "instagram.com",
    "youtube.com",
    "ok.ru",
    "yandex.ru/maps",
    "2gis.ru",
    "apps.apple.com",
    "play.google.com",
    "wa.me",
)


def kassir_widget_params(url: str) -> Optional[dict]:
    if not url.startswith("https://widget.kassir.ru/?"):
        return None
    values = parse_qs(urlsplit(unescape(url)).query)
    params = {
        key: values[key][0]
        for key in ("type", "domain", "id", "key")
        if len(values.get(key, ())) == 1
    }
    if (
        params.get("type") == "E"
        and re.fullmatch(r"[a-z0-9-]+\.kassir\.ru", params.get("domain", ""))
        and re.fullmatch(r"[0-9]{1,12}", params.get("id", ""))
        and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", params.get("key", ""))
    ):
        return params
    return None


def route_known_url(url: str, tc_partner: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """URL of a source we scrape → (parser key, canonical URL), else None."""
    for key, pattern, canonical in _KNOWN_EVENT_URLS:
        m = pattern.match(url.strip())
        if m:
            return key, canonical(m)
    if tc_partner and (match := _TC_WIDGET.match(url.strip())):
        return "ticketscloud", f"https://{tc_partner}.ticketscloud.org/e/{match.group(1)}"
    if params := kassir_widget_params(url.strip()):
        return "kassir_widget", f"https://widget.kassir.ru/?{urlencode(params)}"
    return None


def ticket_links(html: str, tc_partner: Optional[str] = None) -> List[Tuple[str, str]]:
    """Known-source event links and ticket widgets embedded in a page, in order."""
    found = []
    for key, pattern, canonical in _KNOWN_EVENT_URLS:
        if key.startswith("cfg:"):
            continue
        for m in pattern.finditer(html):
            found.append((m.start(), key, canonical(m)))
    for m in _TIMEPAD_WIDGET.finditer(html):
        found.append((m.start(), "timepad", f"https://timepad.ru/event/{m.group(1)}/"))
    for m in _KASSIR_WIDGET_LINK.finditer(html):
        if route := route_known_url(m.group()):
            found.append((m.start(), *route))
    if tc_partner:
        for pattern in (_TC_WIDGET, _TC_EVENT_ATTR):
            for m in pattern.finditer(html):
                found.append(
                    (
                        m.start(),
                        "ticketscloud",
                        f"https://{tc_partner}.ticketscloud.org/e/{m.group(1)}",
                    )
                )
    seen, result = set(), []
    for _, key, url in sorted(found):
        if url not in seen:
            seen.add(url)
            result.append((key, url))
    return result


def is_public_ip(ip: str) -> bool:
    """False for loopback/private/link-local/reserved addresses (SSRF guard)."""
    addr = ipaddress.ip_address(ip)
    return addr.is_global and not addr.is_multicast


def url_event_id(url: str, index: int = 0) -> str:
    """Stable event_id for an event found on an arbitrary page."""
    digest = hashlib.sha1(url.strip().encode()).hexdigest()[:16]
    return f"URL-{digest}" + (f"-{index}" if index else "")


def parse_local_datetime(value) -> Optional[datetime.datetime]:
    """ISO string → aware datetime; naive values are Moscow local time."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.datetime.combine(
                datetime.date.fromisoformat(text[:10]), datetime.time()
            )
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return dt.astimezone(MSK)


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _is_event_type(node) -> bool:
    return any(str(t).endswith("Event") for t in _as_list(node.get("@type")))


def _walk_jsonld(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk_jsonld(item)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "subEvent", "itemListElement", "item"):
            if key in node:
                yield from _walk_jsonld(node[key])


def _text(value) -> Optional[str]:
    if isinstance(value, dict):
        value = value.get("name") or value.get("url") or value.get("@id")
    if isinstance(value, list):
        value = next((v for v in value if v), None)
        return _text(value)
    value = str(value).strip() if value else ""
    return value or None


def _jsonld_address(location) -> Tuple[Optional[str], Optional[str]]:
    for loc in _as_list(location):
        if not isinstance(loc, dict):
            return None, _text(loc)
        address = loc.get("address")
        if isinstance(address, dict):
            parts = [address.get("streetAddress"), address.get("addressLocality")]
            address = ", ".join(str(p).strip() for p in parts if p)
        return _text(loc.get("name")), _text(address)
    return None, None


def _jsonld_price(offers) -> Tuple[Optional[str], Optional[int]]:
    prices = []
    for offer in _as_list(offers):
        if not isinstance(offer, dict):
            continue
        for key in ("price", "lowPrice"):
            try:
                prices.append(
                    float(str(offer.get(key)).replace(",", ".").replace(" ", ""))
                )
            except (TypeError, ValueError):
                pass
    if not prices:
        return None, None
    low = int(min(prices))
    if low == 0:
        return "Бесплатно", 0
    return (f"от {low}₽" if len(set(prices)) > 1 else f"{low}₽"), low


def jsonld_events(html: str, *, include_offer_links: bool = False, timing_proof: bool = False) -> List[dict]:
    """schema.org Event objects from JSON-LD blocks, normalized to our fields."""
    soup = BeautifulSoup(html, "lxml")
    events = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text() or "", strict=False)
        except ValueError:
            continue
        for node in _walk_jsonld(data):
            if not _is_event_type(node) or not node.get("name"):
                continue
            place, address = _jsonld_address(node.get("location"))
            price, price_int = _jsonld_price(node.get("offers"))
            events.append(
                {
                    "title": _text(node.get("name")),
                    "description": _text(node.get("description")),
                    "from_date": parse_local_datetime(node.get("startDate")),
                    "to_date": parse_local_datetime(node.get("endDate")),
                    "place": place,
                    "address": address,
                    "price": price,
                    "price_int": price_int,
                    "image": _text(node.get("image")),
                    "url": _text(node.get("url")),
                }
            )
            if timing_proof:
                events[-1]["timing"] = {
                    key: node.get(key) for key in ("startDate", "endDate", "duration", "eventStatus")
                }
            if include_offer_links:
                offer_links = {
                    _text(offer.get("url"))
                    for offer in _as_list(node.get("offers"))
                    if isinstance(offer, dict) and offer.get("url")
                }
                if len(offer_links) == 1:
                    events[-1]["ticket_url"] = offer_links.pop()
    return [e for e in events if e["from_date"]]


def _yandex_single_start(html, timestamp):
    """A day-level Yandex JSON-LD placeholder is never a start time on its own."""
    def walk(node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)

    starts, sessions = [], set()
    prefix = "window['__APOLLO_STATE__'] = "
    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script"):
        text = (script.string or "").strip()
        if not text.startswith(prefix):
            continue
        try:
            state, _ = json.JSONDecoder().raw_decode(text[len(prefix):].lstrip())
            for node in walk(state):
                regularity = node.get("regularity")
                if isinstance(regularity, dict) and regularity.get("singleShowtime"):
                    if not any(node.get(k) is False for k in ("isMultiSession", "hasMultiSession", "multiSession")):
                        return None
                    starts.append(timestamp(regularity["singleShowtime"]))
                if node.get("__typename") == "ScheduleSession":
                    sessions.add(timestamp(node.get("datetime")))
        except (ValueError, RecursionError):
            return None
    return starts[0] if len(starts) == 1 and starts[0] and sessions == {starts[0]} else None


def verified_session_end(event, html):
    """A conservative correction from the *same* source occurrence, never an AI date."""
    def timestamp(raw):
        if isinstance(raw, datetime.datetime):
            raw = raw.isoformat()
        if not isinstance(raw, str) or not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
            return None
        try:
            dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=MSK)).astimezone(MSK)

    def words(raw):
        return " ".join(re.findall(r"[^\W_]+", str(raw or "").casefold()))

    start, old = timestamp(event.get("from_date")), timestamp(event.get("to_date"))
    title = words(event.get("title"))
    addresses = [f" {words(event.get(k))} " for k in ("address", "source_address")]
    if not start or not title or not old:
        return None
    matches = []
    occurrences = jsonld_events(html, timing_proof=True)
    for item in occurrences:
        timing = item["timing"]
        if words(item.get("title")) != title:
            continue
        source_start = timestamp(timing["startDate"])
        day_placeholder = (
            source_start and source_start.time() == datetime.time() and
            source_start.date() == start.date() and source_start == timestamp(timing["endDate"])
        )
        if day_placeholder and len(occurrences) == 1 and item.get("url") == event.get("url") and (
            editorial_source_host(event["url"]) == "afisha.yandex.ru"
        ):
            # Yandex represents the calendar date as a zero-length midnight slot.
            # Its separate, single schedule instance must agree with this row.
            if _yandex_single_start(html, timestamp) != start:
                return None
            timing = {**timing, "endDate": None}
        elif source_start != start:
            continue
        venue = [words(item.get(k)) for k in ("place", "address")]
        if not any(v and f" {v} " in addr for v in venue for addr in addresses):
            # If there are multiple otherwise matching rows, never guess a venue.
            return None
        if timing["eventStatus"] and not str(timing["eventStatus"]).endswith("EventScheduled"):
            return None
        end = timestamp(timing["endDate"])
        duration = re.fullmatch(r"PT(?:(\d{1,2})H)?(?:(\d{1,3})M)?", str(timing["duration"] or ""))
        if duration and any(duration.groups()):
            computed = start + datetime.timedelta(hours=int(duration[1] or 0), minutes=int(duration[2] or 0))
            if end and end != computed:
                return None
            if not end and not timing["endDate"]:
                end = computed
        if not end or not start < end < start + datetime.timedelta(days=1):
            return None
        matches.append(end)
    if len(matches) != 1 or matches[0] == old:
        return None
    return {"source": event["url"], "start": start.isoformat(), "previous": old.isoformat(),
            "end": matches[0].isoformat(), "evidence": "schema.org/Event"}


def meta_image(html: str) -> Optional[str]:
    """og:image of the page."""
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("meta", property="og:image") or soup.find(
        "meta", attrs={"name": "og:image"}
    )
    if not tag:
        return None
    return (tag.get("content") or "").strip() or None


def checkout_links(root, base_url: str) -> List[str]:
    links = []
    for a in root.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        label = a.get_text(" ", strip=True)
        if href.startswith("http") and _TICKET_WORDS.search(f"{label} {href}"):
            if not any(h in href for h in _SOCIAL_HOSTS) and href not in links:
                links.append(href)
    return links


def has_price_text(digest: str) -> bool:
    return bool(_PRICE_LINE.search(digest))


def page_digest(html: str, base_url: str, max_chars: int = 6000) -> str:
    """Compact page text for the model: meta, main text, ticket links, price lines."""
    soup = BeautifulSoup(html, "lxml")
    head = []
    if soup.title and soup.title.string:
        head.append(f"Заголовок страницы: {soup.title.string.strip()}")
    for attr, name in (
        ("property", "og:title"),
        ("property", "og:description"),
        ("name", "description"),
    ):
        tag = soup.find("meta", attrs={attr: name})
        if tag and tag.get("content"):
            head.append(f"{name}: {tag['content'].strip()}")

    links = checkout_links(soup, base_url)

    root = soup.find("main") or soup.find("article") or soup.body or soup
    # Some event pages wrap the main content in an unclosed navigation header.
    for tag in root(_DROP_TAGS):
        tag.decompose()
    lines = [ln.strip() for ln in root.get_text("\n").splitlines()]
    lines = [ln for ln in lines if ln]
    body = "\n".join(lines)

    tail = []
    if links:
        tail.append("Ссылки на билеты/регистрацию:\n" + "\n".join(links[:10]))
    head_text = "\n".join(head)
    budget = max_chars - len(head_text) - sum(len(t) for t in tail) - 20
    if len(body) > budget:
        prices = [ln for ln in lines if _PRICE_LINE.search(ln) and len(ln) < 200][:10]
        if prices:
            tail.append("Строки с ценами:\n" + "\n".join(prices))
            budget -= len(tail[-1])
        body = body[: max(budget, 0)]
    return "\n\n".join(p for p in [head_text, body, *tail] if p)


def normalize_candidate(
    raw: dict, now: datetime.datetime, category_names: List[str]
) -> Tuple[Optional[dict], Optional[str]]:
    """Validate an extracted event: (clean dict, None) or (None, reject reason)."""
    title = (raw.get("title") or "").strip()
    if not title:
        return None, "no_title"
    if raw.get("is_online"):
        return None, "online"
    if raw.get("in_city") is False:
        return None, "other_city"
    from_date = raw.get("from_date")
    if not isinstance(from_date, datetime.datetime):
        from_date = parse_local_datetime(from_date)
    to_date = raw.get("to_date")
    if not isinstance(to_date, datetime.datetime):
        to_date = parse_local_datetime(to_date)
    if from_date is None:
        return None, "no_date"
    if to_date is not None and to_date < from_date:
        to_date = None
    if (to_date or from_date) < now:
        return None, "past"
    if from_date > now + datetime.timedelta(days=550):
        return None, "too_far"

    price_int = raw.get("price_int")
    try:
        price_int = int(price_int) if price_int is not None else None
    except (TypeError, ValueError):
        price_int = None
    category = raw.get("category")
    if category not in category_names:
        category = None
    place = (raw.get("place") or "").strip()
    address = (raw.get("address") or "").strip()
    if place and address.lower().startswith(place.lower()):
        place = ""
    return {
        "title": title[:250],
        "description": (raw.get("description") or "").strip(),
        "from_date": from_date,
        "to_date": to_date or from_date + datetime.timedelta(hours=2),
        "address": ", ".join(p for p in (place, address) if p),
        "price": (raw.get("price") or "").strip() or None,
        "price_int": price_int,
        "category": category,
        "image": raw.get("image"),
        "ticket_url": raw.get("ticket_url"),
    }, None


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()
