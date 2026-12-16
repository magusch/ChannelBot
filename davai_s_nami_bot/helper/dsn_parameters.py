import json, logging, time

from davai_s_nami_bot.celery_app import celery_app, redis_client
from davai_s_nami_bot import city_context
from davai_s_nami_bot.city_context import current_city

log = logging.getLogger(__name__)

_PARAMETERS_TTL = 90000
_SOURCE_KEY = "__parameter_sources__"


def fetch_and_store_parameters(parameters=None):
    """Fetch DSN parameters from Django, parse them, and store each site in Redis.

    Shared by the daily Celery ``update_parameters`` task and the reactive,
    synchronous refresh in ``DSNParameters.read_param``. The reactive path calls
    this directly (rather than dispatching the Celery task and polling Redis)
    because the caller may itself be the only worker that would run that task —
    send-task-and-wait then deadlocks until the 15s poll times out and we fall
    back to defaults.

    Per city: Django answers ``?city=`` with that city's rows merged over the
    shared (``all``) ones, and the blobs go to ``parameters:<city>:<site>``.

    Returns the parsed ``{site: {param_name: [values]}}`` dict. Raises
    ``requests`` exceptions on transport failure and ``ValueError`` when the
    response isn't JSON (a stale session redirected to the HTML login page) so
    the Celery task's autoretry can heal a transient failure within the run.
    """
    # Imported lazily to keep this module free of the dsn_site_session import
    # (which reads BASE_URL at import time) during early/partial imports.
    from davai_s_nami_bot import dsn_site_session

    response = dsn_site_session.parameter_for_dsn_channel(parameters or {})
    try:
        parsed = response.json()
    except ValueError as e:
        log.error(
            f"fetch_and_store_parameters: Django response wasn't valid JSON "
            f"(status={response.status_code}), likely a stale/expired session "
            f"redirecting to the HTML login page: {e}"
        )
        raise

    dsn_parameters = {}
    sources = {}
    for param in parsed:
        value = param["value"]

        full_value = str(param.get("full_value", "") or "").strip()
        if full_value:
            value += f"\n{full_value}"

        site = param["site"]
        name = param["parameter_name"]
        if site == "dsn_site":
            sources[name] = {"id": param.get("id"), "city_id": param.get("city_id")}
        if site not in dsn_parameters:
            dsn_parameters[site] = {name: [value]}
        elif name not in dsn_parameters[site]:
            dsn_parameters[site][name] = [value]
        else:
            dsn_parameters[site][name].append(param["value"])

    revision = str(time.time())
    for site, params in dsn_parameters.items():
        blob = params
        if site == "dsn_site":
            blob = {**params, _SOURCE_KEY: {"revision": revision, "rows": sources}}
        redis_client.setex(_blob_key(site), _PARAMETERS_TTL, json.dumps(blob))
        redis_client.setex(_revision_key(site), _PARAMETERS_TTL, revision)

    return dsn_parameters


def _blob_key(site):
    return f'parameters:{current_city()}:{site}'


def _legacy_blob(site):
    """The pre-multicity blob ``parameters:<site>`` — the default city's data
    from before the deploy. Read only when the per-city key is missing and
    Django cannot be reached, so the first minutes after a deploy (or a Django
    outage right then) do not drop SPb to code-default prompts."""
    if current_city() != city_context.DEFAULT_CITY:
        return None
    try:
        return redis_client.get(f'parameters:{site}')
    except Exception as e:  # noqa: BLE001
        log.warning(f"DSNParameters: legacy blob for {site!r} unreadable: {e}")
        return None


def _revision_key(site):
    return f'{_blob_key(site)}:rev'


def _current_revision(site):
    """Revision marker stored next to the blob, as str; None if unavailable."""
    try:
        value = redis_client.get(_revision_key(site))
    except Exception as e:  # noqa: BLE001 — Redis hiccup must not break lookups
        log.warning(f"DSNParameters: revision check for {site!r} failed: {e}")
        return None
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    return value


class DSNParameters:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(DSNParameters, cls).__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        self._sites_by_city = {}
        self._absent_by_city = {}
        self.update_interval = 3600
        self.start()

    # In-memory copies are per city: the same singleton serves every city a
    # worker runs, and Kazan must not read SPb's cached prompts or org lists.

    @property
    def sites(self):
        return self.__dict__.setdefault('_sites_by_city', {}).setdefault(
            current_city(), {}
        )

    @sites.setter
    def sites(self, value):
        self.__dict__.setdefault('_sites_by_city', {})[current_city()] = value

    @property
    def _absent_sites(self):
        return self.__dict__.setdefault('_absent_by_city', {}).setdefault(
            current_city(), {}
        )

    @_absent_sites.setter
    def _absent_sites(self, value):
        self.__dict__.setdefault('_absent_by_city', {})[current_city()] = value

    def start(self):
        cached_site_params = redis_client.get(_blob_key('dsn_site'))
        if not cached_site_params:
            self.update_parameters()

        self._wait_for_parameters()

    def _wait_for_parameters(self, timeout=15, interval=1):
        """
        Waits for parameters to appear in Redis for up to timeout seconds.
        Falls back to defaults if parameters do not appear.
        """
        start_time = time.time()
        while time.time() - start_time < timeout:
            cached_site_params = redis_client.get(_blob_key('dsn_site')) or _legacy_blob(
                'dsn_site'
            )
            if cached_site_params:
                self._parameters_ready = True
                return
            time.sleep(interval)

        self._parameters_ready = False

    def default_params(self, site_name):
        list_params = {}
        if site_name == 'timepad':
            list_params = ['bad_keywords', 'approved_organization', 'boring_organization',
                           'exclude_categories', 'city', 'price_max']
        elif site_name == 'radario':
            list_params = ['city']
        elif site_name == 'ticketscloud':
            list_params = ['org_id']
        elif site_name == 'qtickets':
            list_params = ['city_id']
        elif site_name == 'vk':
            list_params = ['city', 'city_id']
        elif site_name == 'mts':
            list_params = ['city']
        elif site_name == 'culture':
            list_params = ['city']
        elif site_name == 'kassir':
            list_params = ['city_domain', 'categories']
        elif site_name in ('afisha', 'yandex', 'tripster'):
            list_params = ['city']

        if site_name not in self.sites.keys():
            self.sites[site_name] = {"params": {}, "last_updated": time.time()}

        for key_param in list_params:
            if key_param not in self.sites[site_name]['params'].keys():
                self.sites[site_name]["params"][key_param] = []

    def site_parameters(self, key, last=0):
        site_params = self.read_param('dsn_site')
        if key in site_params.keys():
            if last == 1:
                return site_params[key][-1]
            else:
                return site_params[key]
        else:
            return None

    def task_parameter(self, key, task=None):
        """``<key>_<task>`` if set, else the shared ``<key>``."""
        if task:
            value = self.site_parameters(f'{key}_{task}', last=1)
            if value and str(value).strip():
                return value
        return self.site_parameters(key, last=1)

    def site_parameter_with_source(self, key):
        """Return the last value and its provenance from the same cache snapshot."""
        site = self._read_site('dsn_site')
        values = site["params"].get(key)
        if not values:
            return None, {}
        metadata = site.get("sources", {})
        return values[-1], {
            "source": site.get("source", "unknown"),
            "redis_revision": metadata.get("revision") or site.get("rev"),
            **metadata.get("rows", {}).get(key, {}),
        }

    def read_param(self, site):
        return self._read_site(site)["params"]

    def _read_site(self, site):
        revision = _current_revision(site)
        if site not in self.sites.keys() or self._is_stale(site) or self._is_outdated(
            site, revision
        ):
            source = "redis"
            cached_params = redis_client.get(_blob_key(site))
            if cached_params is None:
                known_sites = None
                absent = self._is_absent_in_django(site)
                if absent:
                    log.debug(
                        f"DSNParameters: Django defines no parameters for {site!r}, "
                        f"serving code defaults without a refresh."
                    )
                else:
                    log.warning(
                        f"DSNParameters: '{_blob_key(site)}' missing from Redis, "
                        f"refreshing synchronously from Django."
                    )
                    try:
                        known_sites = set(fetch_and_store_parameters())
                    except Exception as e:
                        # Transport failure / stale session / bad JSON — fall
                        # through to the in-memory or default fallback below.
                        log.error(
                            f"DSNParameters: synchronous refresh triggered by "
                            f"{site!r} failed: {e}"
                        )
                    cached_params = redis_client.get(_blob_key(site))
                    if cached_params is None and known_sites is None:
                        cached_params = _legacy_blob(site)
                        if cached_params is not None:
                            source = "legacy_redis"
                            log.warning(
                                f"DSNParameters: serving pre-multicity "
                                f"'parameters:{site}' until Django answers."
                            )
                if cached_params is None:
                    now = time.time()
                    if absent or (known_sites is not None and site not in known_sites):
                        # Django answered fine and simply has no such site: a
                        # scraper whose config lives in settings.json only.
                        # Remember it so the next lookup skips the refresh.
                        if not absent:
                            self._absent_sites[site] = _current_revision('dsn_site')
                            log.info(
                                f"DSNParameters: Django defines no parameters for "
                                f"{site!r}; callers use their own defaults "
                                f"(settings.json). Not an error."
                            )
                    elif site in self.sites and self.sites[site].get("params"):
                        log.warning(
                            f"DSNParameters: refresh for {site!r} failed, serving "
                            f"this process's stale in-memory copy until the next "
                            f"refresh window ({self.update_interval}s)."
                        )
                        snapshot = {
                            **self.sites[site],
                            "last_updated": now,
                            "source": "stale_memory",
                        }
                        self.sites[site] = snapshot
                        return snapshot
                    elif known_sites is None:
                        log.warning(
                            f"DSNParameters: no parameters available for {site!r} "
                            f"(Redis empty, Django unreachable). site_parameters() "
                            f"will return None and callers fall back to their "
                            f"hardcoded defaults until the next refresh window "
                            f"({self.update_interval}s)."
                        )
                    else:
                        log.warning(
                            f"DSNParameters: Django returned parameters for "
                            f"{site!r} but Redis has no blob for it — serving "
                            f"defaults until the next refresh window."
                        )
                    self.sites[site] = {
                        "params": {},
                        "last_updated": now,
                        "is_default": True,
                    }
                    self.default_params(site)
                    return self.sites[site]

            params = json.loads(cached_params)
            metadata = params.pop(_SOURCE_KEY, {})
            self.sites[site] = {
                "params": params,
                "sources": metadata,
                "source": source,
                "last_updated": time.time(),
                "is_default": False,
                # Older cache blobs keep the revision only in the companion key.
                "rev": metadata.get("revision") or _current_revision(site),
            }

        self.default_params(site)
        return self.sites[site]

    def _is_absent_in_django(self, site):
        """True when a previous refresh showed Django has no such site.

        Tied to the 'dsn_site' revision at that moment, so a later full refresh
        (someone added the parameter in Django) makes us look again.
        """
        if site not in self._absent_sites:
            return False
        return self._absent_sites[site] == _current_revision('dsn_site')

    def _is_stale(self, site):
        last_updated = self.sites.get(site, {}).get("last_updated", 0)
        return (time.time() - last_updated) > self.update_interval

    def _is_outdated(self, site, revision):
        """True when Redis holds a newer revision than this process last loaded.

        An unknown revision (Redis without the marker — e.g. a blob written by an
        older deploy) is not treated as outdated: otherwise every lookup would
        reload the blob until the next full refresh writes the marker.
        """
        if revision is None:
            return False
        return self.sites.get(site, {}).get("rev") != revision

    def update_parameters(self):
        celery_app.send_task(
            'davai_s_nami_bot.celery_tasks.update_parameters',
        )


dsn_parameters = DSNParameters()
