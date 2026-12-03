"""Fetcher tests with a fake HTTP session (no network)."""

from cr_watcher.fetch import Fetcher, build_url, make_session

from conftest import FIXTURES, fixture_path


class FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class FakeSession:
    """Serves page 0 from a fixture with its info line rewritten to '2 pages',
    and page 1 from another fixture (relabelled), counting every request."""

    def __init__(self):
        self.urls = []
        p0 = fixture_path("38.331").read_text(encoding="utf-8")
        self.p0 = p0.replace("2261 items in 12 pages", "12 items in 2 pages").replace(
            "</body>", '<input type="hidden" name="__VIEWSTATE" value="AAAA"></body>')
        # Page 1: same rows with CR numbers shifted so keys differ
        self.p1 = p0.replace(">5950<", ">5850<").replace(">5947<", ">5847<").replace(">5946<", ">5846<")

    def get(self, url, timeout):
        self.urls.append(url)
        return FakeResponse(self.p1 if url.endswith("pageindex=1") else self.p0)


def test_build_url_uses_portal_release_ids(cfg):
    assert cfg.release_ids == [193, 194, 195, 196]
    assert build_url("24.501", cfg.release_ids, 3) == (
        "https://portal.3gpp.org/ChangeRequests.aspx?q=1&specnumber=24.501&release=193,194,195,196&pageindex=3")


def test_fetch_follows_pages_and_caches(cfg):
    sess = FakeSession()
    f = Fetcher(cfg, session=sess)
    res = f.fetch_spec("38.331")

    assert len(sess.urls) == 2 and sess.urls[1].endswith("pageindex=1")
    assert (res.pages_fetched, res.total_pages, res.complete) == (2, 2, True)
    assert len(res.records) == 12

    # Cached copies exist and have the ViewState stripped
    cached = sorted(cfg.cache_dir.glob("*.html"))
    assert len(cached) == 2
    assert 'name="__VIEWSTATE"' not in cached[0].read_text(encoding="utf-8")

    # Second fetch within the TTL is served from the cache: no new requests
    Fetcher(cfg, session=sess).fetch_spec("38.331")
    assert len(sess.urls) == 2


def test_duplicate_rows_across_pages_are_dropped(cfg):
    sess = FakeSession()
    sess.p1 = sess.p0  # page 1 repeats page 0 (happens if rows shift while paging)
    res = Fetcher(cfg, session=sess).fetch_spec("38.331")
    assert len(res.records) == 6 and res.duplicates == 6


def test_offline_mode_reads_fixture_folder(cfg):
    res = Fetcher(cfg, offline_dir=FIXTURES).fetch_spec("24.501")
    assert res.pages_fetched == 1 and res.total_pages == 27 and not res.complete
    assert len(res.records) == 6


def test_proxy_from_config(cfg):
    cfg.proxy = "http://proxy.example:8080"
    s = make_session(cfg)
    assert s.proxies["https"] == "http://proxy.example:8080"


class BuggyPortal:
    """Mimics the portal bug found on 3 Dec 2026: the all-releases query returns a
    short page 1, so some rows are never listed; per-release queries are complete."""

    def __init__(self):
        self.urls = []
        base = fixture_path("38.331").read_text(encoding="utf-8")   # 6 real rows
        # all-releases query: says 18 items in 3 pages; p1 comes back with only its last row
        self.all_p0 = base.replace("2261 items in 12 pages", "18 items in 3 pages")
        p1_full = (base.replace(">5950<", ">5850<").replace(">5947<", ">5847<").replace(">5946<", ">5846<")
                       .replace("2261 items in 12 pages", "18 items in 3 pages"))
        rows = p1_full.split('<tr class="rg')
        self.all_p1 = rows[0] + '<tr class="rg' + rows[-1]                # keep only 1 of 6 rows
        self.all_p2 = (base.replace(">5950<", ">5750<").replace(">5947<", ">5747<").replace(">5946<", ">5746<")
                           .replace("2261 items in 12 pages", "18 items in 3 pages"))
        # per-release query for Rel-19 (194) holds the 6 page-1 rows, complete
        self.rel194 = p1_full.replace("18 items in 3 pages", "6 items in 1 pages")
        self.empty = base.replace("2261 items in 12 pages", "0 items in 1 pages").split('<tr class="rg')[0] + "</table></div></div></body></html>"

    def get(self, url, timeout):
        self.urls.append(url)
        if "release=193,194,195,196" in url:
            page = url.rsplit("=", 1)[1]
            return FakeResponse({"0": self.all_p0, "1": self.all_p1, "2": self.all_p2}[page])
        if "release=196&" in url:     # Rel-21: the portal answers with its error page
            return FakeResponse("<html><title>3GPP Portal</title><body>A critical error has occurred. "
                                "Please check the Event Viewer for further details.</body></html>")
        return FakeResponse(self.rel194 if "release=194&" in url else self.empty)


def test_short_page_triggers_per_release_pass(cfg):
    sess = BuggyPortal()
    res = Fetcher(cfg, session=sess).fetch_spec("38.331")
    assert res.sliced and res.missing == 0 and res.complete
    assert len(res.records) == 18
    assert any("release=194&" in u for u in sess.urls)
    # each per-release slice has its own cache file
    assert any(p.name.startswith("portal_38331_rel19_p0") for p in cfg.cache_dir.iterdir())


def test_rows_still_missing_are_reported(cfg):
    sess = BuggyPortal()
    sess.rel194 = sess.empty          # the per-release pass cannot recover them either
    res = Fetcher(cfg, session=sess).fetch_spec("38.331")
    assert res.sliced and res.missing == 5 and not res.complete


def test_portal_error_page_is_not_cached(cfg):
    sess = BuggyPortal()
    Fetcher(cfg, session=sess).fetch_spec("38.331")
    assert not any("rel21" in p.name for p in cfg.cache_dir.iterdir())
