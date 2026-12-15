import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from sqlalchemy import select

from app import models
from app.bncap.ingest import (FetchError, HttpFetcher, changed_since, dir_pages, discover,
                              discover_with_dates, live_pages, run_ingestion)
from tests.helpers import DZ, FIXTURES, NX, FakeFetcher, pages_of

def test_ingest_creates_rows_and_maps_models(db, html):
    f = FakeFetcher({DZ: html["dzire"], NX: html["nexon"]})
    res = run_ingestion(db, pages_of(f, [DZ, NX]))
    assert (res.seen, res.created, res.failed, res.unmapped) == (2, 2, 0, 0)
    rows = {r.external_id: r for r in db.scalars(select(models.SafetyRating))}
    assert rows["tata-nexon"].car_model.slug == "nexon"
    assert rows["maruti-dzire-gasoline"].car_model.brand.slug == "maruti-suzuki"
    assert rows["tata-nexon"].source_url == NX
    assert rows["tata-nexon"].fetched_at is not None


def test_second_run_is_unchanged_and_only_touches_last_checked(db, html):
    f = FakeFetcher({DZ: html["dzire"]})
    run_ingestion(db, pages_of(f, [DZ]))
    first = db.scalars(select(models.SafetyRating)).one()
    fetched, checked = first.fetched_at, first.last_checked_at
    res = run_ingestion(db, pages_of(f, [DZ]))
    assert (res.created, res.updated, res.unchanged) == (0, 0, 1)
    assert db.scalars(select(models.SafetyRating)).one().fetched_at == fetched
    assert db.scalars(select(models.SafetyRating)).one().last_checked_at >= checked
    assert len(db.scalars(select(models.SafetyRating)).all()) == 1


def test_changed_page_updates_in_place(db, html):
    run_ingestion(db, pages_of(FakeFetcher({DZ: html["dzire"]}), [DZ]))
    changed = html["dzire"].replace("29.46 / 32.00 Adult", "30.10 / 32.00 Adult")
    res = run_ingestion(db, pages_of(FakeFetcher({DZ: changed}), [DZ]))
    assert (res.created, res.updated) == (0, 1)
    row = db.scalars(select(models.SafetyRating)).one()
    assert row.aop_score == 30.10


def test_unmapped_page_is_stored_with_null_model(db, html):
    ev = html["nexon"].replace("/vehicle/tata-nexon/", "/vehicle/tata-nexon-ev/")
    url = "https://www.bncap.in/vehicle/tata-nexon-ev/"
    res = run_ingestion(db, pages_of(FakeFetcher({url: ev}), [url]))
    assert (res.created, res.unmapped) == (1, 1)
    assert db.scalars(select(models.SafetyRating)).one().model_id is None


def test_one_bad_page_does_not_stop_the_run(db, html):
    bad = "https://www.bncap.in/vehicle/broken/"
    f = FakeFetcher({bad: "<html>oops</html>", DZ: html["dzire"], NX: html["nexon"]})
    res = run_ingestion(db, pages_of(f, [DZ, bad, NX]))
    assert (res.created, res.failed, res.aborted) == (2, 1, False)
    assert "broken" in res.errors[0]


def test_run_aborts_after_consecutive_failures(db, html):
    urls = [f"https://www.bncap.in/vehicle/bad-{i}/" for i in range(8)] + [DZ]
    f = FakeFetcher({**{u: "<html>x</html>" for u in urls}, DZ: html["dzire"]})
    res = run_ingestion(db, pages_of(f, urls), max_consecutive_failures=3)
    assert res.aborted and res.failed == 3 and res.seen == 3
    assert db.scalars(select(models.SafetyRating)).all() == []


def test_run_is_logged(db, html):
    run_ingestion(db, pages_of(FakeFetcher({DZ: html["dzire"]}), [DZ]))
    run = db.scalars(select(models.IngestionRun)).one()
    assert (run.seen, run.created, run.failed) == (1, 1, 0) and run.finished_at >= run.started_at


def test_raw_snapshot_saved_only_when_content_changes(db, html, tmp_path):
    f = FakeFetcher({DZ: html["dzire"]})
    run_ingestion(db, pages_of(f, [DZ]), raw_dir=tmp_path)
    assert len(list(tmp_path.glob("maruti-dzire-gasoline__*.html"))) == 1
    run_ingestion(db, pages_of(f, [DZ]), raw_dir=tmp_path)
    assert len(list(tmp_path.glob("*.html"))) == 1


def test_discover_uses_index_then_vehicle_sitemaps():
    idx = (FIXTURES / "sitemap_index_sample.xml").read_text()
    veh = (FIXTURES / "sitemap_vehicle_sample.xml").read_text()
    f = FakeFetcher({"https://www.bncap.in/wp-sitemap.xml": idx,
                     "https://www.bncap.in/wp-sitemap-posts-vehicle-1.xml": veh})
    urls = discover(f)
    assert len(urls) == 3 and DZ in urls and NX in urls
    assert not any("page-1" in c for c in f.calls)      # never fetched unrelated sitemaps


def test_offline_dir_mode_ingests_saved_pages(db):
    expected = len([p for p in FIXTURES.glob("*.html") if p.stem != "list"])   # vehicle pages only
    assert expected >= 6
    res = run_ingestion(db, dir_pages(FIXTURES))
    assert (res.created, res.failed) == (expected, 0)   # list page and sitemaps are skipped


# ---------------- HttpFetcher against a real local server ----------------

@pytest.fixture()
def server():
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            seen.append((self.path, self.headers.get("User-Agent")))
            if self.path == "/drop":                  # close without answering: a connection reset
                self.close_connection = True
                return
            if self.path == "/flaky":                 # reset on the first request, then fine
                if sum(1 for p, _ in seen if p == "/flaky") == 1:
                    self.close_connection = True
                    return
                body = b"<html>recovered</html>"
            elif self.path == "/robots.txt":
                body = b"User-agent: *\nDisallow: /private/\n"
            elif self.path == "/boom":
                self.send_response(500); self.end_headers(); return
            else:
                body = b"<html>hello</html>"
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers(); self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


def make(**kw):
    return HttpFetcher("me@example.com", delay=0, allow_http=True, sleep=lambda s: None, **kw)


def test_fetcher_identifies_itself_and_fetches(server):
    base, seen = server
    assert make().get(base + "/page") == "<html>hello</html>"
    assert all(ua.startswith("CarPlatformBot/0.1 (+me@example.com)") for _, ua in seen)


def test_fetcher_obeys_robots_txt(server):
    base, seen = server
    with pytest.raises(FetchError, match="robots"):
        make().get(base + "/private/secret")
    assert ("/private/secret", seen[-1][1]) not in seen      # never even requested


def test_fetcher_requires_contact_and_https():
    with pytest.raises(ValueError):
        HttpFetcher("")
    with pytest.raises(FetchError, match="non-https"):
        HttpFetcher("me@example.com").get("http://www.bncap.in/")


def test_fetcher_gives_up_after_retries(server):
    base, seen = server
    with pytest.raises(FetchError):
        make(retries=1).get(base + "/boom")
    assert sum(1 for p, _ in seen if p == "/boom") == 2


def test_fetcher_fails_closed_if_robots_unreadable():
    f = make()
    f._request = lambda url: (_ for _ in ()).throw(FetchError("HTTP 503 for robots"))
    with pytest.raises(FetchError, match="robots"):
        f.get("http://127.0.0.1:9/x")


# ---- regression: "WinError 10054 / connection reset" crashed the run with a traceback ----

def test_fetcher_retries_after_a_connection_reset(server):
    base, seen = server
    assert make(retries=2).get(base + "/flaky") == "<html>recovered</html>"
    assert sum(1 for p, _ in seen if p == "/flaky") == 2


def test_fetcher_turns_repeated_resets_into_fetcherror_not_a_crash(server):
    base, seen = server
    with pytest.raises(FetchError, match="giving up"):
        make(retries=2).get(base + "/drop")
    assert sum(1 for p, _ in seen if p == "/drop") == 3          # 1 try + 2 retries, then stop


def test_a_reset_page_is_counted_as_failed_and_the_run_continues(db, html):
    class Resetting(FakeFetcher):
        def get(self, url):
            if "flaky" in url:
                raise FetchError(f"giving up on {url}: [WinError 10054]")
            return super().get(url)
    f = Resetting({DZ: html["dzire"]})
    flaky = "https://www.bncap.in/vehicle/flaky/"
    res = run_ingestion(db, pages_of(f, [flaky, DZ]))
    assert (res.created, res.failed, res.aborted) == (1, 1, False)


# ---- every run leaves a log row, even a crashed one ----

def test_crashed_run_is_still_logged_and_the_error_surfaces(db, html):
    def pages():
        yield DZ, (lambda: html["dzire"])
        raise RuntimeError("boom")
    with pytest.raises(RuntimeError):
        run_ingestion(db, pages())
    run = db.scalars(select(models.IngestionRun)).one()
    assert run.aborted and run.created == 1 and "boom" in run.notes
    assert len(db.scalars(select(models.SafetyRating)).all()) == 1      # work before the crash is kept


def test_discovery_failure_is_logged_too(db):
    def pages():
        raise FetchError("giving up on sitemap: [WinError 10054]")
        yield
    with pytest.raises(FetchError):
        run_ingestion(db, pages())
    run = db.scalars(select(models.IngestionRun)).one()
    assert run.aborted and run.seen == 0 and "10054" in run.notes


# ---------------- incremental runs: use the site's own "last modified" dates ----------------

SITEMAP_INDEX = (FIXTURES / "sitemap_index_sample.xml").read_text()


def sitemap(*entries):
    body = "".join(f"<url><loc>{u}</loc><lastmod>{m}</lastmod></url>" for u, m in entries)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'


SITE = FakeFetcher({
    "https://www.bncap.in/wp-sitemap.xml": SITEMAP_INDEX,
    "https://www.bncap.in/wp-sitemap-posts-vehicle-1.xml": sitemap(
        ("https://www.bncap.in/vehicle/kia-sorento/", "2026-12-09T08:33:23+00:00"),     # new to us
        ("https://www.bncap.in/vehicle/tata-nexon/", "2026-11-06T08:25:27+00:00"),      # changed since Oct 25
        ("https://www.bncap.in/vehicle/maruti-dzire-gasoline/", "2026-10-01T10:19:13+00:00"),  # unchanged
        ("https://www.bncap.in/vehicle/tata-curvv/", "2026-09-21T07:42:18+00:00")),     # unchanged
})
def SLUGS(gen):
    return [u.rsplit("/", 2)[-2] for u, _ in gen]


def test_discover_with_dates_keeps_the_sites_modified_dates():
    found = dict(discover_with_dates(SITE))
    assert found["https://www.bncap.in/vehicle/tata-nexon/"] == "2026-11-06T08:25:27+00:00"
    assert discover(SITE) == [u for u, _ in discover_with_dates(SITE)]


@pytest.mark.parametrize("lastmod, expected", [
    ("2026-11-06T08:25:27+00:00", True),     # after the cutoff
    ("2026-10-25T00:00:00+00:00", True),     # exactly on the cutoff counts as changed
    ("2026-10-24T23:59:59+00:00", False),    # one second before
    ("2026-10-25T05:30:00+05:30", True),     # = 2026-10-25 00:00 UTC: timezones are honoured
    ("2026-10-25T04:00:00+05:30", False),    # = 2026-10-24 22:30 UTC
    ("2026-11-06T08:25:27Z", True),
    ("2026-11-06", True),                    # a bare date
    (None, True),                            # unknown: fetch it to be safe
    ("garbage", True),
])
def test_changed_since(lastmod, expected):
    from datetime import datetime
    assert changed_since(lastmod, datetime(2026, 10, 25)) is expected


def test_default_fetches_every_page_listed():
    assert SLUGS(live_pages(SITE)) == ["kia-sorento", "tata-nexon", "maruti-dzire-gasoline", "tata-curvv"]


def test_since_picks_new_pages_and_pages_changed_after_the_date():
    from datetime import datetime
    info, said = {}, []
    got = SLUGS(live_pages(SITE, since=datetime(2026, 10, 25), known_slugs={"tata-nexon", "maruti-dzire-gasoline",
                                                                          "tata-curvv"}, info=info, log=said.append))
    assert got == ["kia-sorento", "tata-nexon"]
    assert info == {"total": 2, "on_site": 4} and said == ["The site lists 4 pages; fetching 2."]


def test_new_only_skips_everything_we_already_have():
    got = SLUGS(live_pages(SITE, new_only=True, known_slugs={"tata-nexon", "maruti-dzire-gasoline", "tata-curvv"}))
    assert got == ["kia-sorento"]


def test_limit_applies_after_selection():
    assert SLUGS(live_pages(SITE, limit=2)) == ["kia-sorento", "tata-nexon"]


# ---------------- progress, time budget, interruption ----------------

def test_progress_reports_every_page_with_its_outcome(db, html):
    bad = "https://www.bncap.in/vehicle/broken/"
    f = FakeFetcher({DZ: html["dzire"], NX: html["nexon"], bad: "<html>x</html>"})
    seen = []
    run_ingestion(db, pages_of(f, [DZ, bad, NX]), progress=lambda *a: seen.append(a))
    assert [(n, u.rsplit("/", 2)[-2], outcome) for n, u, outcome, _, _ in seen] == \
        [(1, "maruti-dzire-gasoline", "created"), (2, "broken", "failed"), (3, "tata-nexon", "created")]
    assert all(isinstance(secs, float) for _, _, _, secs, _ in seen) and seen[1][4]      # failures carry the reason


def test_time_budget_stops_the_run_cleanly_and_marks_it_aborted(db, html):
    import time

    def slow_dzire():
        time.sleep(0.12)
        return html["dzire"]
    pages = [(DZ, slow_dzire), (NX, lambda: html["nexon"])]
    res = run_ingestion(db, pages, time_budget=0.05)
    assert (res.seen, res.created, res.aborted) == (1, 1, True)
    assert "time budget" in res.errors[-1]
    run = db.scalars(select(models.IngestionRun)).one()
    assert run.aborted and "time budget" in run.notes
    assert len(db.scalars(select(models.SafetyRating)).all()) == 1          # what finished is kept


def test_ctrl_c_is_logged_as_aborted_not_as_a_clean_run(db, html):
    def pages():
        yield DZ, (lambda: html["dzire"])
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        run_ingestion(db, pages(), source="bncap-live")
    run = db.scalars(select(models.IngestionRun)).one()
    assert run.aborted and "interrupted" in run.notes and run.created == 1
    from app.bncap.audit import run_audit
    live = next(f for f in run_audit(db) if f.check == "live_freshness")
    assert live.severity == "WARN"                  # an interrupted run must never count as verification


def test_cli_incremental_run_end_to_end(db, html, monkeypatch, tmp_path, capsys):
    """--since fetches only new/changed pages, prints progress, labels the run, and exits 0."""
    import app.db
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.bncap import ingest as ing
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(app.db, "engine", engine)
    monkeypatch.setattr(app.db, "SessionLocal", Session)
    monkeypatch.setenv("BNCAP_BOT_CONTACT", "me@example.com")
    with Session() as s:                                   # we already hold the Dzire (unchanged on the site)
        run_ingestion(s, pages_of(FakeFetcher({DZ: html["dzire"]}), [DZ]))
    served = FakeFetcher({**SITE.pages, NX: html["nexon"]})
    monkeypatch.setattr(ing, "HttpFetcher", lambda *a, **k: served)

    monkeypatch.setattr(sys, "argv", ["x", "--live", "--since", "2026-10-25", "--raw-dir", str(tmp_path / "raw")])
    code = ing.main()
    out = capsys.readouterr().out
    assert "The site lists 4 pages; fetching 3." in out         # sorento (new), nexon (changed), curvv (not held)
    assert "[2/3] created   tata-nexon" in out
    assert "[1/3] failed    kia-sorento" in out                  # the fake site has no page for it
    assert code == 0
    assert "maruti-dzire-gasoline" not in out                   # held and unchanged on the site: never fetched
    with Session() as s:
        last = s.scalars(select(models.IngestionRun).order_by(models.IngestionRun.id.desc())).first()
        assert last.source == "bncap-live-incremental"


def test_cli_exit_code_is_1_when_the_run_aborts(db, monkeypatch, tmp_path, capsys):
    """Six pages listed, none reachable: five failures in a row abort the run, and the command says so."""
    import app.db
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.bncap import ingest as ing
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(app.db, "engine", engine)
    monkeypatch.setattr(app.db, "SessionLocal", Session)
    monkeypatch.setenv("BNCAP_BOT_CONTACT", "me@example.com")
    pages = [(f"https://www.bncap.in/vehicle/gone-{i}/", "2026-12-01T00:00:00+00:00") for i in range(6)]
    down = FakeFetcher({"https://www.bncap.in/wp-sitemap.xml": SITEMAP_INDEX,
                        "https://www.bncap.in/wp-sitemap-posts-vehicle-1.xml": sitemap(*pages)})
    monkeypatch.setattr(ing, "HttpFetcher", lambda *a, **k: down)
    monkeypatch.setattr(sys, "argv", ["x", "--live", "--raw-dir", str(tmp_path / "raw")])
    assert ing.main() == 1
    out = capsys.readouterr().out
    assert "[5/6] failed" in out and "[6/6]" not in out and "aborted=True" in out
    with Session() as s:
        assert s.scalars(select(models.IngestionRun)).one().aborted
