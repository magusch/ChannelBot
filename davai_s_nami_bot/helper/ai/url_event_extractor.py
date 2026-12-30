"""Event from any URL: our parsers → ticket widgets → JSON-LD → cheap LLM."""

import datetime
import os
import socket
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, UnicodeDammit
from openai import OpenAI, OpenAIError

from ... import events_new
from ... import scoring
from ...logger import get_logger
from ...settings.settings_loader import settings
from .. import page_event
from .answer_parser import parse_event_answer
from .openai_models import chat_kwargs, create_chat_completion
from .query_analyzer import PROVIDER_CONFIGS, PROVIDER_OPENAI

log = get_logger(__name__)

MAX_PAGE_BYTES = 3_000_000
MAX_REDIRECTS = 5
MAX_WIDGET_LINKS = 3
MAX_EVENTS = 5
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0 Safari/537.36"
)
URL_SOURCE = "URL"


class FetchError(Exception):
    pass


@dataclass
class ExtractionResult:
    url: str
    method: Optional[str] = None
    events: List[dict] = field(default_factory=list)
    rejected: List[dict] = field(default_factory=list)
    error: Optional[str] = None
    tokens: int = 0

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "method": self.method,
            "events": [_json_safe(e) for e in self.events],
            "rejected": self.rejected,
            "error": self.error,
            "tokens": self.tokens,
        }


def _json_safe(event: dict) -> dict:
    return {
        k: (v.isoformat() if isinstance(v, (datetime.date, datetime.datetime)) else v)
        for k, v in event.items()
    }


def _config() -> dict:
    return (getattr(settings, "features", None) or {}).get("url_extractor") or {}


def _check_host(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError("bad_url")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or None)
    except socket.gaierror:
        raise FetchError("dns")
    if not all(page_event.is_public_ip(info[4][0]) for info in infos):
        raise FetchError("private_address")


def fetch_page(url: str, timeout: float = 15) -> tuple:
    """GET a public page with SSRF and size guards → (final_url, html)."""
    for _ in range(MAX_REDIRECTS + 1):
        _check_host(url)
        try:
            resp = requests.get(
                url,
                timeout=(5, timeout),
                allow_redirects=False,
                stream=True,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"},
            )
        except requests.RequestException as e:
            raise FetchError(f"request: {type(e).__name__}")
        if resp.is_redirect:
            url = urljoin(url, resp.headers.get("Location", ""))
            resp.close()
            continue
        if resp.status_code >= 400:
            raise FetchError(f"http_{resp.status_code}")
        if "html" not in resp.headers.get("Content-Type", "html"):
            raise FetchError("not_html")
        body = b""
        for chunk in resp.iter_content(64 * 1024):
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                break
        resp.close()
        content_type = resp.headers.get("Content-Type", "")
        declared = (
            [content_type.split("charset=")[-1].strip()]
            if "charset=" in content_type
            else []
        )
        return url, UnicodeDammit(body, declared).unicode_markup or ""
    raise FetchError("too_many_redirects")


def editorial_source_context(url: str, event=None):
    """Fetch once; use only a supported event page for a verified timing correction."""
    try:
        if not page_event.editorial_source_host(url):
            return "", None
        final_url, html = fetch_page(url, timeout=4)
        if not page_event.editorial_source_host(final_url):
            return "", None
        excerpt = page_event.page_digest(html, final_url, max_chars=3500)[:3500]
        proof = (page_event.verified_session_end(event, html)
                 if event and url.rstrip("/") == final_url.rstrip("/") else None)
        return excerpt, proof
    except (FetchError, requests.RequestException, ValueError) as exc:
        log.info("Editorial source unavailable: %s", type(exc).__name__)
        return "", None


def editorial_source_excerpt(url: str) -> str:
    return editorial_source_context(url)[0]


def _parser_call(key: str, url: str):
    """Our escraper parser for ``key`` → ParserEvent or None."""
    if key.startswith("cfg:"):
        return _cfg_parser_call(key.removeprefix("cfg:"), url)
    if key == "kassir_widget":
        return _kassir_widget_call(url)
    if key == "tripster":
        parser = events_new.get_tripster_parser()
        kwargs = {"exp_url": url}
    elif key == "ticketscloud":
        parser = events_new.Ticketscloud(use_proxy=events_new._use_proxy(key))
        kwargs = {"event_url": url, "city": settings.city_name}
    else:
        parser = {
            "timepad": events_new.timepad_parser,
            "radario": events_new.radario_parser,
            "qtickets": events_new.qt_parser,
            "kassir": events_new.kassir_parser,
            "mts": events_new.mts_parser,
            "culture": events_new.culture_parser,
            "afisha": events_new.afisha_parser,
            "yandex": events_new.yandex_parser,
        }.get(key)
        kwargs = {"event_url": url}
    if parser is None:
        return None
    try:
        raw = parser.get_event(tags=events_new.ALL_EVENT_TAGS, **kwargs)
    except Exception as e:
        log.warning(f"url_extractor: {key} parser failed on {url}: {e}")
        return None
    if raw is None:
        return None
    event = events_new.ParserEvent.from_parser(raw).to_dict()
    return event if event.get("title") and event.get("from_date") else None


def _kassir_widget_call(url: str):
    params = page_event.kassir_widget_params(url)
    if not params:
        return None
    session_id = params["id"]
    proxy = os.environ.get("PROXY") if events_new._use_proxy("kassir") else None
    try:
        response = requests.get(
            f"https://api.kassir.ru/api/event-page-kit/{session_id}",
            params={
                "domain": params["domain"],
                "widgetKey": params["key"],
                "platformState": "website",
            },
            proxies={"http": proxy, "https": proxy} if proxy else None,
            timeout=(5, 8),
            allow_redirects=False,
        )
        if response.status_code != 200:
            log.info("Kassir widget session %s returned HTTP %s", session_id, response.status_code)
            return None
        body = response.json()
        payload = body.get("data") or body
        session = payload.get("event") or {}
        if str(session.get("id")) != session_id or not session.get("dateRange"):
            return None
        activity = payload.get("activity") or {}
        parser = events_new.Kassir(use_proxy=False)
        raw = parser.parse(
            {
                "activity": {**activity, **session, "priceRange": session.get("priceRange") or {}},
                "venue": session.get("venue") or {},
                "city": params["domain"],
            },
            tags=events_new.ALL_EVENT_TAGS,
        )
        candidate = events_new.ParserEvent.from_parser(raw).to_dict()
        price_range = session.get("priceRange") or {}
        minimum, maximum = price_range.get("min"), price_range.get("max")
        if type(minimum) in (int, float) and 0 <= minimum < 2**31:
            candidate["price_int"] = int(minimum)
            if type(maximum) in (int, float) and minimum < maximum < 2**31:
                candidate["price"] = f"{minimum:g}–{maximum:g}₽"
        candidate["ticket_url"] = url
        return candidate if candidate.get("title") and candidate.get("from_date") else None
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError) as exc:
        log.info("Kassir widget session %s unavailable: %s", session_id, type(exc).__name__)
        return None


def _cfg_parser_call(site: str, url: str):
    config = events_new.CFG_SITES.get(site)
    if not config:
        return None
    parser = events_new.ConfigScraper(use_proxy=events_new._use_proxy("cfg"))
    listing_url = config["base_url"] + config.get("listing_url", "/")
    try:
        _, html = fetch_page(listing_url, timeout=4)
        listing = BeautifulSoup(html, "lxml")
        matches = []
        for card in listing.select(config["card_selector"]):
            link = card.select_one(config["card_link_selector"])
            href = (link or card).get("href")
            if not href or page_event.route_known_url(urljoin(listing_url, href)) != (
                f"cfg:{site}", url
            ):
                continue
            matches.append(card)
        if len(matches) != 1:
            return None
        card_data = parser._parse_listing_card(matches[0], config)
        if not config.get("detail_date_selector") and not parser._allowed_card_date(
            card_data, config
        ):
            return None
        # Keep the listing URL spelling used by scheduled CFG for the same ID.
        raw = parser.get_event(
            event_url=card_data["url"],
            site=site,
            card_data=card_data,
            tags=events_new.ALL_EVENT_TAGS,
        )
        if raw and raw.title and raw.date_from and raw.is_registration_open:
            event = events_new.ParserEvent.from_parser(raw)
            data = event.to_dict()
            if not _valid_price(event.price_int) and page_event.kassir_widget_params(
                event.ticket_url or ""
            ):
                candidate = _kassir_widget_call(event.ticket_url)
                if (
                    candidate and candidate["from_date"] == event.from_date
                    and _matching_cfg_candidate(event, [candidate])
                ):
                    _merge_cfg_candidate(data, candidate, event.url, candidate["ticket_url"])
            return data
    except (FetchError, requests.RequestException, ValueError) as exc:
        log.info("CFG URL lookup failed for %s: %s", site, type(exc).__name__)
    return None


def _matching_cfg_candidate(event, candidates):
    def local(dt):
        if dt.tzinfo:
            return dt.astimezone(page_event.MSK)
        return dt.replace(tzinfo=page_event.MSK)

    start = local(event.from_date)
    title = scoring.normalize_title_tokens(event.title)
    matches = []
    for candidate in candidates:
        date = candidate.get("from_date")
        other_title = scoring.normalize_title_tokens(candidate.get("title"))
        if not isinstance(date, datetime.datetime) or local(date).date() != start.date():
            continue
        if title and (
            title == other_title
            or (
                min(len(title), len(other_title)) >= 2
                and (title <= other_title or other_title <= title)
            )
        ):
            matches.append(candidate)
    if len(matches) == 1:
        return matches[0]
    exact_time = [item for item in matches if local(item["from_date"]) == start]
    return exact_time[0] if len(exact_time) == 1 else {}


def _valid_price(value):
    return type(value) is int and 0 <= value < 2**31


def _merge_cfg_candidate(data, candidate, base_url, ticket_url=None):
    for field in ("full_text", "address", "image", "category"):
        value = candidate.get(field)
        if value and not (data.get(field) or "").strip(" ,"):
            data[field] = urljoin(base_url, value) if field == "image" else value
    price = candidate.get("price_int")
    if _valid_price(price) and not _valid_price(data.get("price_int")):
        data["price_int"] = price
        data["price"] = candidate.get("price") or ("Бесплатно" if price == 0 else f"{price}₽")
    if ticket_url and data.get("ticket_url") in (None, "", data["url"], base_url):
        absolute_url = urljoin(base_url, ticket_url)
        if urlsplit(absolute_url).scheme in ("http", "https"):
            data["ticket_url"] = absolute_url


class UrlEventExtractor:
    """Find the event(s) behind an arbitrary URL as cheaply as possible."""

    def __init__(self, fetch=fetch_page, llm=None, now=None):
        self.fetch = fetch
        self._llm = llm
        self.now = now or datetime.datetime.now(page_event.MSK)
        self.cfg = _config()

    def extract(self, url: str) -> ExtractionResult:
        url = url.strip()
        result = ExtractionResult(url=url)

        tc_partner = getattr(events_new.vibe_parser, "partner", None)
        known = page_event.route_known_url(url, tc_partner)
        if known:
            if known[0].startswith("cfg:"):
                site = events_new.CFG_SITES.get(known[0].removeprefix("cfg:"))
                if site and not events_new._in_current_city(site["city"]):
                    result.rejected.append({"title": None, "reason": "other_city"})
                    return result
            event = _parser_call(*known)
            if event:
                result.method, result.events = "parser", [event]
                return result

        try:
            final_url, html = self.fetch(url)
        except FetchError as e:
            result.error = f"fetch: {e}"
            return result

        links = page_event.ticket_links(html, tc_partner=tc_partner)
        if 0 < len(links) <= MAX_WIDGET_LINKS:
            found = [e for e in (_parser_call(k, u) for k, u in links) if e]
            if found:
                result.method, result.events = "widget", found
                return result

        image = page_event.meta_image(html)
        ld = page_event.jsonld_events(html)[:MAX_EVENTS]
        if ld:
            self._accept(result, ld, final_url, image, "jsonld")
            if result.events:
                return result

        self._extract_with_llm(result, html, final_url, image)
        return result

    def enrich_cfg_event(self, event: events_new.ParserEvent) -> events_new.ParserEvent:
        """Fill gaps from the venue page and its checkout for the same event."""
        if not event.url or not event.from_date:
            return event
        data = event.to_dict()
        tc_partner = getattr(events_new.vibe_parser, "partner", None)
        known = page_event.route_known_url(event.url, tc_partner)
        if known and not known[0].startswith("cfg:"):
            parsed = _parser_call(*known)
            candidate = _matching_cfg_candidate(event, [parsed]) if parsed else {}
            if candidate:
                _merge_cfg_candidate(
                    data, candidate, event.url, candidate.get("ticket_url") or known[1]
                )
                if _valid_price(data.get("price_int")):
                    return events_new.ParserEvent(**data)

        explicit_ticket = data.get("ticket_url")
        if explicit_ticket == event.url:
            explicit_ticket = None
        ticket_route = (
            page_event.route_known_url(explicit_ticket, tc_partner) if explicit_ticket else None
        )
        try:
            final_url, html = self.fetch(event.url)
        except (FetchError, requests.RequestException, ValueError):
            log.info("CFG event page unavailable for %s", event.event_id)
            if not ticket_route or ticket_route[0] != "kassir_widget":
                return events_new.ParserEvent(**data)
            final_url, html = event.url, ""

        self._merge_cfg_jsonld(event, data, final_url, html)
        links = page_event.ticket_links(html, tc_partner=tc_partner)
        if explicit_ticket == final_url:
            explicit_ticket = None
            ticket_route = None
        if ticket_route:
            links = [ticket_route]
        if 0 < len(links) <= MAX_WIDGET_LINKS:
            parsed = []
            for key, url in links:
                if (key, url) == known:
                    continue
                candidate = _parser_call(key, url)
                if candidate:
                    if key == "kassir_widget" and candidate["from_date"] != event.from_date:
                        continue
                    parsed.append(
                        {**candidate, "ticket_url": candidate.get("ticket_url") or url}
                    )
            candidate = _matching_cfg_candidate(event, parsed)
            if candidate:
                _merge_cfg_candidate(data, candidate, final_url, candidate["ticket_url"])

        soup = BeautifulSoup(html, "lxml")
        root = soup.find("main") or soup.find("article") or soup
        checkout = [
            url for url in page_event.checkout_links(root, final_url)
            if url not in (event.url, final_url) and not page_event.route_known_url(url, tc_partner)
            and urlsplit(url).fragment == ""
        ]
        pages = [(final_url, html, None)]
        checkout_url = explicit_ticket if not ticket_route else None
        if len(checkout) == 1 and data.get("ticket_url") in (None, "", event.url):
            checkout_url = checkout[0]
        if checkout_url and (not _valid_price(data.get("price_int")) or not explicit_ticket):
            try:
                ticket_page, ticket_html = self.fetch(checkout_url)
            except (FetchError, requests.RequestException, ValueError):
                log.info("CFG checkout unavailable for %s", event.event_id)
            else:
                if ticket_page != final_url:
                    pages.append((ticket_page, ticket_html, checkout_url))
                    self._merge_cfg_jsonld(
                        event, data, ticket_page, ticket_html, checkout_url
                    )

        for url, body, ticket in pages:
            if _valid_price(data.get("price_int")):
                break
            digest = page_event.page_digest(
                body, url, max_chars=int(self.cfg.get("max_chars", 6000))
            )
            if not page_event.has_price_text(digest):
                continue
            result = ExtractionResult(url)
            self._extract_with_llm(
                result, body, url, page_event.meta_image(body), digest=digest, timeout=12
            )
            candidate = _matching_cfg_candidate(event, result.events)
            if candidate:
                extracted_ticket = candidate.get("ticket_url")
                if not ticket and extracted_ticket in checkout:
                    ticket = extracted_ticket
                _merge_cfg_candidate(data, candidate, url, ticket)
        return events_new.ParserEvent(**data)

    def _merge_cfg_jsonld(self, event, data, url, html, ticket_url=None):
        result = ExtractionResult(url)
        self._accept(
            result, page_event.jsonld_events(html, include_offer_links=True),
            url, page_event.meta_image(html), "jsonld",
        )
        candidate = _matching_cfg_candidate(event, result.events)
        if candidate:
            offer_url = candidate.get("ticket_url")
            if offer_url == url:
                offer_url = None
            _merge_cfg_candidate(data, candidate, url, ticket_url or offer_url)

    def _accept(self, result, candidates, page_url, image, method):
        names = list(scoring.CATEGORY_ID_TO_NAME.values())
        for i, raw in enumerate(candidates):
            clean, reason = page_event.normalize_candidate(raw, self.now, names)
            if reason:
                result.rejected.append({"title": raw.get("title"), "reason": reason})
                continue
            img = clean["image"] or (image if len(candidates) == 1 else None)
            result.events.append(
                {
                    "event_id": page_event.url_event_id(page_url, i),
                    "title": clean["title"],
                    "full_text": clean["description"],
                    "url": page_url,
                    "ticket_url": clean["ticket_url"] or page_url,
                    "from_date": clean["from_date"],
                    "to_date": clean["to_date"],
                    "address": clean["address"],
                    "price": clean["price"] or "",
                    "price_int": (
                        -1 if clean["price_int"] is None else clean["price_int"]
                    ),
                    "category": clean["category"] or "",
                    "image": urljoin(page_url, img) if img else "",
                    "source": URL_SOURCE,
                }
            )
        if result.events:
            result.method = method

    # ---- LLM -----------------------------------------------------------

    def _client(self):
        if self._llm is None:
            provider = (self.cfg.get("provider") or PROVIDER_OPENAI).lower()
            pcfg = PROVIDER_CONFIGS[provider]
            kwargs = {"api_key": os.environ.get(pcfg["api_key_env"])}
            if pcfg["base_url"]:
                kwargs["base_url"] = pcfg["base_url"]
            self._llm = (OpenAI(**kwargs), self.cfg.get("model") or pcfg["model"])
        return self._llm

    def _extract_with_llm(self, result, html, page_url, image, *, digest=None, **request_options):
        if digest is None:
            digest = page_event.page_digest(
                html, page_url, max_chars=int(self.cfg.get("max_chars", 6000))
            )
            if len(digest) < 80:
                result.error = "empty_page"
                return
        messages = [
            {"role": "system", "content": system_prompt()},
            {"role": "user", "content": user_prompt(digest, page_url, self.now)},
        ]
        try:
            client, model = self._client()
            completion = create_chat_completion(
                client,
                model,
                messages,
                operation="url_event_extraction",
                response_format={"type": "json_object"},
                **chat_kwargs(model, temperature=0.1, max_tokens=2000),
                **request_options,
            )
        except OpenAIError as e:
            result.error = f"llm: {type(e).__name__}"
            return
        usage = getattr(completion, "usage", None)
        result.tokens = getattr(usage, "total_tokens", 0) or 0
        data = parse_event_answer(completion.choices[0].message.content)
        if not data.get("is_event_page", True) or data.get("is_promo"):
            result.rejected.append(
                {
                    "title": None,
                    "reason": "promo" if data.get("is_promo") else "not_event",
                    "note": data.get("note"),
                }
            )
            return
        candidates = [e for e in data.get("events") or [] if isinstance(e, dict)]
        self._accept(result, candidates[:MAX_EVENTS], page_url, image, "ai")


def system_prompt() -> str:
    return (
        "Ты извлекаешь мероприятия со страницы сайта для городской афиши "
        f"{settings.city_name_gen}. Пиши только то, что есть на странице: ничего не "
        "придумывай и не дополняй. Если поля нет на странице — null."
    )


def user_prompt(digest: str, page_url: str, now: datetime.datetime) -> str:
    categories = ", ".join(scoring.CATEGORY_ID_TO_NAME.values())
    weekday = [
        "понедельник",
        "вторник",
        "среда",
        "четверг",
        "пятница",
        "суббота",
        "воскресенье",
    ][now.weekday()]
    return f"""Сегодня {now:%Y-%m-%d}, {weekday}. Город афиши: {settings.city_name}.
Адрес страницы: {page_url}

Текст страницы:
---
{digest}
---

Ответь строго JSON:
{{
  "is_event_page": true/false,  // страница про конкретное мероприятие (или несколько) с датой
  "is_promo": true/false,       // реклама товара/услуги, курс, распродажа, розыгрыш, вакансия
  "note": "одной фразой, что это за страница",
  "events": [
    {{
      "title": "название мероприятия, как на странице, без даты",
      "description": "3-6 предложений фактов со страницы: что будет, кто участвует, формат",
      "from_date": "YYYY-MM-DDTHH:MM, местное время; если год не указан — ближайший будущий",
      "to_date": "YYYY-MM-DDTHH:MM или null",
      "place": "название площадки или null",
      "address": "улица и дом или null",
      "price": "цена текстом: 500₽ / от 800₽ / Бесплатно / null",
      "price_int": минимальная цена числом, 0 если бесплатно, null если не указана,
      "category": "одна из: {categories}",
      "ticket_url": "ссылка на покупку билета/регистрацию или null",
      "is_online": true/false,
      "in_city": true/false  // проходит в городе афиши
    }}
  ]
}}
Правила: не больше {MAX_EVENTS} мероприятий; если на странице список из многих
мероприятий (афиша площадки) — возьми ближайшие. Прошедшие не включай.
Регулярное мероприятие с несколькими датами — одно, с ближайшей датой."""
