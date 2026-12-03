"""HTML digest test (M3): render week-2 events and check the important bits."""

import re

from cr_watcher import main as cli

from conftest import FIXTURES, WEEK2


def test_digest_content(monkeypatch, cfg):
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    cli.main(["--offline", str(FIXTURES), "backfill"])
    cli.main(["--offline", str(WEEK2), "run"])

    digests = list(cfg.output_dir.glob("cr-digest-*-run2.html"))
    assert len(digests) == 1 and (cfg.output_dir / "latest.html").exists()
    html = digests[0].read_text(encoding="utf-8")

    # One section per watched spec, in config order
    sections = re.findall(r'<h2 id="spec-([\d.]+)"', html)
    assert sections == cfg.specs

    # Totals row: 1 new, 1 revised, 2 status changes
    assert re.search(r"<th>Total</th><th[^>]*>1</th><th[^>]*>1</th><th[^>]*>2</th>", html)

    # Status change highlighted with old -> new
    assert 'class="status_change crrow"' in html
    assert "TSG: – → <span class=\"st ok\">approved</span>" in html
    assert "WG: postponed → <span class=\"st ok\">agreed</span>" in html

    # Links to WG/TSG documents and the CR details page
    assert "contributionUid=R2-2609413" in html          # WG TDoc of CR 5950 rev 1
    assert "contributionUid=RP-262543" in html           # its TSG TDoc
    assert "CrDetails.aspx?CrId=999002" in html          # the new CR 5951

    # Categories in categories_first order within 38.331: F (5947), then B (5951), then A (5950)
    sec = html.split('id="spec-38.331"')[1].split("<h2")[0]
    assert sec.index(">5947<") < sec.index(">5951<") < sec.index(">5950<")

    # Specs without changes say so
    assert "No changes this week." in html


def test_title_is_html_escaped(monkeypatch, cfg, tmp_path):
    """A '<' in a CR title must not break the page."""
    from cr_watcher.report import render
    ctx = {"run": {"run_id": 1}, "run_date": "x", "since": None, "errors": [], "releases": "Rel-18+",
           "categories_first": ["F"], "version": "t", "totals": {"new": 1, "revised": 0, "status_change": 0},
           "sections": [{"spec": "38.331", "counts": {"new": 1, "revised": 0, "status_change": 0},
                         "portal_url": "u", "rows": [{"event": "new", "title": "Fix <script> & co", "cr_label": "1",
                                                      "rev": "-", "category": "F", "release": "Rel-19"}]}]}
    out = render(ctx)
    assert "Fix &lt;script&gt; &amp; co" in out
