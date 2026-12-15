import copy
import functools
import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app import models
from app.bncap.audit import (FAIL, INFO, OK, WARN, Finding, check_coverage, exit_code,
                             format_report, run_audit)
from app.bncap import ingest as ingest_module
from app.bncap.ingest import dir_pages, run_ingestion
from app.bncap.parser import parse_vehicle_page
from app.timeutil import utcnow
from tests.helpers import DZ, FIXTURES, NX, FakeFetcher, pages_of

ROOT = Path(__file__).resolve().parents[1]
_cached_parse = functools.lru_cache(maxsize=None)(parse_vehicle_page)


@pytest.fixture(autouse=True)
def fast_parse(monkeypatch):
    """Parsing the same real pages in every test is slow; parse each distinct page once.
    (The parser itself is tested separately in test_bncap_parser.py.)"""
    monkeypatch.setattr(ingest_module, "parse_vehicle_page",
                        lambda html, url=None: copy.deepcopy(_cached_parse(html, url)))


@pytest.fixture()
def loaded(db):
    """All real fixture pages ingested into a fresh database."""
    run_ingestion(db, dir_pages(FIXTURES))
    return db


def sev(findings, check):
    return next(f for f in findings if f.check == check)


def row(db, slug):
    return db.scalars(select(models.SafetyRating).where(models.SafetyRating.external_id == slug)).one()


# ---------------------------------------------------------------- healthy data

def test_real_fixtures_pass_with_no_failures(loaded):
    findings = run_audit(loaded)
    assert exit_code(findings) == 0
    assert all(f.severity != FAIL for f in findings)
    for name in ("stars_vs_scores", "revision_dates", "parser_warnings", "staleness", "last_run"):
        assert sev(findings, name).severity == OK, name


def test_missing_mapped_cars_are_a_warning_not_a_failure(loaded):
    f = sev(run_audit(loaded), "mapped_cars")        # only 3 of the 7 mapped cars are in the fixtures
    assert f.severity == WARN and any("tata-curvv" in i for i in f.items)


def test_discontinued_and_unmapped_are_reported_as_info(loaded):
    findings = run_audit(loaded)
    assert sev(findings, "discontinued").severity == INFO
    assert "hyundai-tucson-gasoline" in " ".join(sev(findings, "discontinued").items)
    assert "tata-sierra" in sev(findings, "unmapped").items


# ---------------------------------------------------------------- each check catches its own problem

def test_swapped_or_wrong_stars_fail(loaded):
    row(loaded, "tata-sierra").adult_stars = 3          # 31.14 points but 3 stars
    loaded.commit()
    f = sev(run_audit(loaded), "stars_vs_scores")
    assert f.severity == FAIL and any("tata-sierra" in i for i in f.items)


def test_revision_before_assessment_fails(loaded):
    row(loaded, "tata-nexon").revision_text = "Jan 2020"
    loaded.commit()
    assert sev(run_audit(loaded), "revision_dates").severity == FAIL


def test_revision_in_the_future_fails(loaded):
    row(loaded, "tata-nexon").revision_text = "Dec 2099"
    loaded.commit()
    assert sev(run_audit(loaded), "revision_dates").severity == FAIL


def test_unreadable_revision_date_fails(loaded):
    row(loaded, "tata-nexon").revision_text = "sometime soon"
    loaded.commit()
    assert sev(run_audit(loaded), "revision_dates").severity == FAIL


def test_mapped_car_with_no_model_link_fails(loaded):
    row(loaded, "maruti-dzire-gasoline").model_id = None
    loaded.commit()
    f = sev(run_audit(loaded), "mapped_cars")
    assert f.severity == FAIL and any("maruti-dzire-gasoline" in i for i in f.items)


def test_mapped_car_linked_to_the_wrong_model_fails(loaded):
    creta = loaded.scalars(select(models.CarModel).where(models.CarModel.slug == "creta")).one()
    row(loaded, "maruti-dzire-gasoline").model_id = creta.id
    loaded.commit()
    assert sev(run_audit(loaded), "mapped_cars").severity == FAIL


def test_parser_warnings_are_surfaced(loaded):
    row(loaded, "tata-nexon").parse_warnings = ["assessment date not found"]
    loaded.commit()
    f = sev(run_audit(loaded), "parser_warnings")
    assert f.severity == WARN and f.items == ["tata-nexon: assessment date not found"]


def test_discontinued_rating_of_a_listed_car_warns(loaded):
    row(loaded, "maruti-dzire-gasoline").is_current = False
    loaded.commit()
    f = sev(run_audit(loaded), "discontinued")
    assert f.severity == WARN and "maruti-dzire-gasoline" in f.items[0]


def test_stale_ratings_warn(loaded):
    f = sev(run_audit(loaded, now=utcnow() + timedelta(days=30)), "staleness")
    assert f.severity == WARN and len(f.items) == 8
    assert sev(run_audit(loaded, now=utcnow() + timedelta(days=30), stale_days=60), "staleness").severity == OK


def test_empty_database_fails(db):
    findings = run_audit(db)
    assert sev(findings, "staleness").severity == FAIL and exit_code(findings) == 1
    assert sev(findings, "last_run").severity == WARN


def test_aborted_last_run_warns(loaded):
    loaded.add(models.IngestionRun(source="bncap", started_at=utcnow(), finished_at=utcnow(), seen=5,
                                   failed=5, aborted=True, notes="x: The read operation timed out"))
    loaded.commit()
    f = sev(run_audit(loaded), "last_run")
    assert f.severity == WARN and "aborted" in f.message and "timed out" in f.items[0]


# ---------------------------------------------------------------- coverage

def test_coverage_skipped_without_a_list_or_when_site_is_down(loaded):
    rows = loaded.scalars(select(models.SafetyRating)).all()
    assert check_coverage(rows, None).severity == INFO
    f = check_coverage(rows, None, "site unreachable, so not compared (timed out)")
    assert f.severity == INFO and "unreachable" in f.message          # an outage is never a FAIL


def test_coverage_reports_new_and_vanished_pages(loaded):
    rows = loaded.scalars(select(models.SafetyRating)).all()
    have = {r.external_id for r in rows}
    assert check_coverage(rows, set(have)).severity == OK
    f = check_coverage(rows, (have - {"tata-nexon"}) | {"kia-sorento"})
    assert f.severity == WARN
    assert "on the site but not in our database: kia-sorento" in f.items
    assert "in our database but no longer on the site: tata-nexon" in f.items


# ---------------------------------------------------------------- change history

def _ingest(db, url, html):
    return run_ingestion(db, pages_of(FakeFetcher({url: html}), [url]))


def test_unchanged_rerun_records_no_changes(db, html):
    _ingest(db, NX, html["nexon"])
    _ingest(db, NX, html["nexon"])
    assert db.scalars(select(models.RatingChange)).all() == []


def test_star_change_is_recorded_and_flagged_for_review(db, html):
    _ingest(db, NX, html["nexon"])
    pattern = r'(itemprop="ratingValue"[^>]*?content=")5(")'
    assert re.search(pattern, html["nexon"])
    dropped = re.sub(pattern, r"\g<1>4\g<2>", html["nexon"], count=1)      # adult 5 -> 4
    res = _ingest(db, NX, dropped)
    assert res.updated == 1
    ch = db.scalars(select(models.RatingChange)).all()
    assert [(c.external_id, c.field, c.old_value, c.new_value) for c in ch] == \
        [("tata-nexon", "adult_stars", "5", "4")]
    f = sev(run_audit(db), "recent_changes")
    assert f.severity == WARN and "tata-nexon: adult_stars 5 -> 4" in f.items


def test_big_score_move_is_flagged_small_one_is_not(db, html):
    _ingest(db, DZ, html["dzire"])
    _ingest(db, DZ, html["dzire"].replace("29.46 / 32.00 Adult", "29.01 / 32.00 Adult"))   # -0.45
    assert sev(run_audit(db), "recent_changes").severity == INFO
    _ingest(db, DZ, html["dzire"].replace("29.46 / 32.00 Adult", "27.00 / 32.00 Adult"))   # -2.0 more
    f = sev(run_audit(db), "recent_changes")
    assert f.severity == WARN and any("aop_score" in i for i in f.items)


def test_old_changes_age_out_of_the_report(db, html):
    _ingest(db, DZ, html["dzire"])
    _ingest(db, DZ, html["dzire"].replace("29.46 / 32.00 Adult", "27.00 / 32.00 Adult"))
    assert sev(run_audit(db, now=utcnow() + timedelta(days=60)), "recent_changes").severity == OK


# ---------------------------------------------------------------- exit codes and report

def test_exit_codes():
    ok, warn, fail = Finding("a", OK, "m"), Finding("b", WARN, "m"), Finding("c", FAIL, "m")
    assert exit_code([ok]) == 0 and exit_code([ok, warn]) == 0 and exit_code([ok, warn, fail]) == 1
    assert exit_code([ok, warn], strict=True) == 1 and exit_code([ok], strict=True) == 0


def test_report_text_and_truncation():
    many = Finding("x", FAIL, "bad", [f"item {i}" for i in range(12)])
    text = format_report([Finding("ok_check", OK, "fine"), many], max_items=3)
    assert "[FAIL] x: bad" in text and "... and 9 more" in text and "RESULT: FAIL" in text
    assert "RESULT: PASS" in format_report([Finding("a", OK, "fine")])


# ---------------------------------------------------------------- the real commands, end to end

def _run(args, db_path):
    import os
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db_path.as_posix()}"}
    return subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=env, capture_output=True, text=True)


def test_cli_end_to_end_pass_then_fail(tmp_path):
    db = tmp_path / "e2e.db"
    ing = _run(["app.bncap.ingest", "--from-dir", str(FIXTURES), "--raw-dir", str(tmp_path / "raw")], db)
    assert ing.returncode == 0 and "failed=0" in ing.stdout

    good = _run(["app.bncap.audit"], db)
    assert good.returncode == 0 and "RESULT: PASS" in good.stdout

    strict = _run(["app.bncap.audit", "--strict"], db)            # the mapped-cars WARN now fails the run
    assert strict.returncode == 1 and "RESULT: FAIL" in strict.stdout

    js = _run(["app.bncap.audit", "--json"], db)
    assert {f["check"] for f in json.loads(js.stdout)} >= {"stars_vs_scores", "coverage", "last_run"}

    import sqlite3
    con = sqlite3.connect(db)
    con.execute("update safety_ratings set adult_stars = 3 where external_id = 'tata-sierra'")
    con.commit(); con.close()
    bad = _run(["app.bncap.audit"], db)
    assert bad.returncode == 1 and "[FAIL] stars_vs_scores" in bad.stdout and "tata-sierra" in bad.stdout


def test_cli_expected_file_coverage(tmp_path):
    db = tmp_path / "cov.db"
    _run(["app.bncap.ingest", "--from-dir", str(FIXTURES), "--raw-dir", str(tmp_path / "raw")], db)
    exp = tmp_path / "expected.txt"
    exp.write_text("# slugs or URLs\nhttps://www.bncap.in/vehicle/tata-nexon/\nkia-sorento\n")
    out = _run(["app.bncap.audit", "--expected-file", str(exp)], db)
    assert "[WARN] coverage" in out.stdout and "kia-sorento" in out.stdout


# ---------------------------------------------------------------- live vs offline verification

def _run_row(db, source, days_ago=0, **kw):
    t = utcnow() - timedelta(days=days_ago)
    db.add(models.IngestionRun(source=source, started_at=t, finished_at=t, seen=37, **kw))
    db.commit()


def test_yesterdays_situation_is_not_hidden_by_an_offline_reparse(loaded):
    """Clean live run long ago, aborted live run yesterday, clean OFFLINE re-parse today."""
    _run_row(loaded, "bncap-live", days_ago=50)
    _run_row(loaded, "bncap-live", days_ago=1, failed=5, aborted=True, notes="kia-sorento: timed out")
    _run_row(loaded, "bncap-offline", days_ago=0)
    findings = run_audit(loaded)
    live = sev(findings, "live_freshness")
    assert live.severity == WARN and "never" not in live.message
    assert any("aborted" in i for i in live.items) and any("timed out" in i for i in live.items)
    assert sev(findings, "last_run").severity == OK          # the latest run (offline) was clean, as before


def test_recent_clean_live_run_is_ok(loaded):
    _run_row(loaded, "bncap-live", days_ago=3)
    f = sev(run_audit(loaded), "live_freshness")
    assert f.severity == OK and f.items == []


def test_recent_clean_live_run_with_a_later_failed_attempt_is_ok_but_mentions_it(loaded):
    _run_row(loaded, "bncap-live", days_ago=5)
    _run_row(loaded, "bncap-live", days_ago=1, failed=5, aborted=True)
    f = sev(run_audit(loaded), "live_freshness")
    assert f.severity == OK and any("aborted" in i for i in f.items)


def test_old_clean_live_run_warns_and_window_is_configurable(loaded):
    _run_row(loaded, "bncap-live", days_ago=30)
    assert sev(run_audit(loaded), "live_freshness").severity == WARN
    assert sev(run_audit(loaded, live_days=60), "live_freshness").severity == OK


def test_no_live_runs_at_all_warns(loaded):
    _run_row(loaded, "bncap-offline", days_ago=0)
    f = sev(run_audit(loaded), "live_freshness")
    assert f.severity == WARN and "last clean: never" in f.message


def test_unlabelled_legacy_runs_are_ignored_and_explained(db):
    _run_row(db, "bncap", days_ago=1)                      # runs from before runs were labelled
    f = sev(run_audit(db), "live_freshness")
    assert f.severity == WARN and any("not labelled" in i for i in f.items)


def test_cli_labels_runs_offline_and_live(db, html, monkeypatch, tmp_path):
    """The label is what the freshness check relies on, so test both CLI modes."""
    import app.db
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    monkeypatch.setattr(app.db, "engine", engine)
    monkeypatch.setattr(app.db, "SessionLocal", sessionmaker(bind=engine, autoflush=False))
    monkeypatch.setenv("BNCAP_BOT_CONTACT", "me@example.com")

    class FakeHttp:
        def __init__(self, *a, **k): pass
        def get(self, url):
            if url.endswith("wp-sitemap.xml"):
                return (FIXTURES / "sitemap_index_sample.xml").read_text()
            if "wp-sitemap-posts-vehicle" in url:
                return (FIXTURES / "sitemap_vehicle_sample.xml").read_text()
            if url == DZ:
                return html["dzire"]
            raise ingest_module.FetchError(f"HTTP 404 for {url}")
    monkeypatch.setattr(ingest_module, "HttpFetcher", FakeHttp)

    monkeypatch.setattr(sys, "argv", ["x", "--live", "--limit", "1", "--raw-dir", str(tmp_path / "raw_live")])
    ingest_module.main()
    monkeypatch.setattr(sys, "argv", ["x", "--from-dir", str(FIXTURES), "--raw-dir", str(tmp_path / "raw")])
    ingest_module.main()
    with sessionmaker(bind=engine)() as s:
        assert [r.source for r in s.scalars(select(models.IngestionRun).order_by(models.IngestionRun.id))] == \
            ["bncap-live-partial", "bncap-offline"]       # --limit 1 does not verify the whole site


# ---------------------------------------------------------------- full vs incremental vs partial live runs

def test_partial_runs_never_count_as_verification(loaded):
    _run_row(loaded, "bncap-live-partial", days_ago=0)
    f = sev(run_audit(loaded), "live_freshness")
    assert f.severity == WARN and "partial runs do not count" in f.message


def test_incremental_run_is_fresh_but_a_full_refresh_is_still_required(loaded):
    _run_row(loaded, "bncap-live-incremental", days_ago=1)
    f = sev(run_audit(loaded), "live_freshness")
    assert f.severity == WARN and "no full live refresh" in f.message and "last: never" in f.message
    _run_row(loaded, "bncap-live", days_ago=20)                  # a full refresh within 45 days
    assert sev(run_audit(loaded), "live_freshness").severity == OK


def test_full_refresh_window_is_configurable(loaded):
    _run_row(loaded, "bncap-live", days_ago=30)
    _run_row(loaded, "bncap-live-incremental", days_ago=1)
    assert sev(run_audit(loaded), "live_freshness").severity == OK
    assert sev(run_audit(loaded, full_days=20), "live_freshness").severity == WARN
