"""Download CR-list pages from the 3GPP portal (retry, delay, proxy, cache).

Only this module touches the network. One spec = N pages of 200 rows; the
first page tells us N ("5271 items in 27 pages").

Offline mode (--offline DIR) reads saved pages instead, named
    portal_<specdigits>_<anything>_p<page>.html     e.g. portal_38331_rel18plus_p0.html
which is how the test fixtures and the M2 demo run without network.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from cr_watcher.config import Config
from cr_watcher.parse import CrRecord, parse_page

# A module-level logger; messages go wherever main.py configures logging.
log = logging.getLogger(__name__)

PORTAL_CR_LIST = "https://portal.3gpp.org/ChangeRequests.aspx"
USER_AGENT = "cr-watcher/1.0 (weekly CR digest; contact: your-team@example.com)"

# The ASP.NET __VIEWSTATE hidden field is ~40% of each page and useless to us;
# it is stripped before a page is written to the cache.
_VIEWSTATE_RE = re.compile(r'<input[^>]+name="__VIEWSTATE"[^>]*>', re.I)

# What the portal sends instead of an empty list for some queries, e.g. a release
# with no CRs yet (Rel-21 on 3 Dec 2026). Never cached; treated as "no rows" in the
# per-release pass.
PORTAL_ERROR_TEXT = "A critical error has occurred"


def build_url(spec: str, release_ids: list[int], page: int) -> str:
    rel = ",".join(str(r) for r in release_ids)
    return f"{PORTAL_CR_LIST}?q=1&specnumber={spec}&release={rel}&pageindex={page}"


def spec_digits(spec: str) -> str:
    """'38.331' -> '38331' (used in file names)."""
    return spec.replace(".", "")


@dataclass
class FetchResult:
    spec: str
    records: list[CrRecord] = field(default_factory=list)
    pages_fetched: int = 0
    total_pages: int = 0
    total_items: int = 0     # what the portal says it has
    duplicates: int = 0      # rows dropped because the same key appeared twice
    missing: int = 0         # rows the portal says exist but never sent (see fetch_spec)
    sliced: bool = False     # True when the per-release fallback was used

    @property
    def complete(self) -> bool:
        return self.pages_fetched >= self.total_pages and self.missing == 0


def use_os_certificates() -> None:
    """Trust the operating system's certificate store (Windows/macOS).

    Corporate networks often inspect HTTPS with a company root certificate that
    Windows trusts but Python's bundled list does not; `truststore` bridges that.
    It is optional: if it is not installed we silently keep the default.
    """
    try:
        import truststore  # imported here so the package stays optional
        truststore.inject_into_ssl()
    except ImportError:
        pass


def make_session(cfg: Config) -> requests.Session:
    """A requests.Session with automatic retries and an optional proxy."""
    use_os_certificates()
    s = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=3,  # waits 3 s, 6 s, 12 s ... between attempts
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.headers["User-Agent"] = USER_AGENT
    if cfg.proxy:
        s.proxies = {"http": cfg.proxy, "https": cfg.proxy}
    # With no proxy in config, requests still honours HTTPS_PROXY / HTTP_PROXY env vars.
    return s


class Fetcher:
    def __init__(self, cfg: Config, session: requests.Session | None = None,
                 offline_dir: Path | None = None):
        self.cfg = cfg
        # `a or b` returns a if it is truthy, else b - a common default idiom.
        self.session = session or make_session(cfg)
        self.offline_dir = offline_dir
        self._last_request = 0.0  # time of the last real network request

    # ---- single page --------------------------------------------------------
    def _cache_path(self, spec: str, page: int, release_ids: list[int]) -> Path:
        if release_ids == self.cfg.release_ids:
            rel = f"{self.cfg.min_release}-{self.cfg.max_release}"
        else:  # a per-release slice, e.g. rel19 for [194]
            rel = "-".join(str(r - 175) for r in release_ids)
        return self.cfg.cache_dir / f"portal_{spec_digits(spec)}_rel{rel}_p{page}.html"

    def _offline_page(self, spec: str, page: int) -> str | None:
        assert self.offline_dir is not None
        matches = sorted(self.offline_dir.glob(f"portal_{spec_digits(spec)}_*p{page}.html"))
        return matches[0].read_text(encoding="utf-8") if matches else None

    def get_page(self, spec: str, page: int, release_ids: list[int] | None = None) -> str | None:
        """Return the page HTML, or None if it is not available offline."""
        release_ids = release_ids or self.cfg.release_ids
        if self.offline_dir:
            return self._offline_page(spec, page)

        cache = self._cache_path(spec, page, release_ids)
        if cache.exists():
            age_h = (time.time() - cache.stat().st_mtime) / 3600
            if age_h < self.cfg.cache_ttl_hours:
                log.debug("cache hit %s (%.1f h old)", cache.name, age_h)
                return cache.read_text(encoding="utf-8")

        # Politeness delay between real requests (not between cache hits).
        wait = self.cfg.request_delay_s - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)

        url = build_url(spec, release_ids, page)
        log.info("GET %s", url)
        resp = self.session.get(url, timeout=self.cfg.timeout_s)
        self._last_request = time.time()
        resp.raise_for_status()  # raises requests.HTTPError for 4xx/5xx

        html = _VIEWSTATE_RE.sub("", resp.text)
        if PORTAL_ERROR_TEXT in html:
            log.info("portal error page for %s (not cached)", url)
            return html
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(html, encoding="utf-8")
        return html

    # ---- whole spec ---------------------------------------------------------
    def _fetch_slice(self, spec: str, release_ids: list[int], res: FetchResult,
                     seen: set, rows_seen: set, main: bool) -> int:
        """Fetch every page of one query and add new rows to res. Returns the portal's item count.

        seen      - keys (spec, cr_no, rev) already in res.records
        rows_seen - (key, wg_doc) pairs, used only to measure completeness
        main      - True for the first, all-releases query (sets the page totals)
        """
        page, total_pages, total_items = 0, 1, 0
        while True:
            html = self.get_page(spec, page, release_ids)
            if html is None:
                if page == 0:
                    raise FileNotFoundError(f"no offline page for {spec} in {self.offline_dir}")
                log.info("%s: offline pages stop at p%d of %d", spec, page - 1, total_pages)
                break

            if not main and page == 0 and PORTAL_ERROR_TEXT in html:
                # e.g. a release with no CRs yet: the portal shows an error page
                log.info("%s: no list for release %s (portal error page) - skipped",
                         spec, ",".join(f"Rel-{r - 175}" for r in release_ids))
                return 0
            parsed = parse_page(html, expected_spec=spec)
            if page == 0:
                total_items, total_pages = parsed.total_items, parsed.total_pages
                if main:
                    res.total_items, res.total_pages = total_items, total_pages
            if main:
                res.pages_fetched += 1

            for rec in parsed.records:
                rows_seen.add((rec.key, rec.wg_doc))
                if rec.key in seen:       # set membership test is O(1), like a hash set
                    if main:
                        res.duplicates += 1
                    continue
                seen.add(rec.key)
                res.records.append(rec)

            page += 1
            if page >= total_pages:
                break
            if page >= self.cfg.max_pages_per_spec:
                log.warning("%s: stopping at max_pages_per_spec=%d", spec, page)
                break
        return total_items

    def fetch_spec(self, spec: str) -> FetchResult:
        """Fetch and parse every page of one spec (newest rows first).

        Portal bug (found 3 Dec 2026): for some specs the portal sends only a few
        rows for pageindex=1 (e.g. 38.300: 2 of 200), so whole stretches of CRs are
        never listed. Which rows go missing depends on the query, so when a spec
        comes back short we fetch it again one release at a time and merge the
        two results. Whatever is still missing is reported in `missing`.
        """
        res = FetchResult(spec=spec)
        seen: set[tuple[str, str, str]] = set()
        rows_seen: set = set()
        self._fetch_slice(spec, self.cfg.release_ids, res, seen, rows_seen, main=True)

        if self.offline_dir is None and len(rows_seen) < res.total_items:
            log.warning("%s: portal sent %d of %d rows - fetching again one release at a time",
                        spec, len(rows_seen), res.total_items)
            res.sliced = True
            for rel in self.cfg.release_ids:
                self._fetch_slice(spec, [rel], res, seen, rows_seen, main=False)
            res.missing = max(res.total_items - len(rows_seen), 0)
            if res.missing:
                log.warning("%s: still %d of %d rows missing after the per-release pass",
                            spec, res.missing, res.total_items)
            else:
                log.info("%s: all %d rows recovered", spec, res.total_items)

        if res.duplicates:
            log.warning("%s: %d duplicate rows ignored", spec, res.duplicates)
        return res
