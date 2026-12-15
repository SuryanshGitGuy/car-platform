"""Automated audit of the safety-ratings data.

    python -m app.bncap.audit                      # checks the local database
    python -m app.bncap.audit --coverage           # also compares against bncap.in's sitemap
    python -m app.bncap.audit --strict --json      # WARN fails the run too; machine-readable

Every check reports OK / INFO / WARN / FAIL.
  FAIL  the data is wrong or impossible. Exit code 1.
  WARN  a human should take a look (a star count changed, a page vanished, data is stale).
  INFO  worth knowing, nothing to do.
The audit proves our data agrees with the official source and with itself. It cannot prove the
official source is right.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models
from ..timeutil import utcnow
from .mapping import BNCAP_TO_MODEL
from .parser import parse_month_year, slug_from_url

OK, INFO, WARN, FAIL = "OK", "INFO", "WARN", "FAIL"
_RANK = {OK: 0, INFO: 1, WARN: 2, FAIL: 3}


@dataclass
class Finding:
    check: str
    severity: str
    message: str
    items: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- the checks

def check_stars_vs_scores(rows) -> Finding:
    bad = []
    for side, stars, score in (("adult", "adult_stars", "aop_score"),
                               ("child", "child_stars", "cop_score")):
        for a in rows:
            for b in rows:
                if (a.agency == b.agency and getattr(a, score) > getattr(b, score)
                        and getattr(a, stars) < getattr(b, stars)):
                    bad.append(f"{side}: {a.external_id} has {getattr(a, score)} points but "
                               f"{getattr(a, stars)} stars, while {b.external_id} has "
                               f"{getattr(b, score)} points and {getattr(b, stars)} stars")
    if bad:
        return Finding("stars_vs_scores", FAIL,
                       "a higher score has fewer stars (stars swapped, or a page changed format)", bad)
    return Finding("stars_vs_scores", OK, f"a higher score never has fewer stars ({len(rows)} ratings)")


def check_parser_warnings(rows) -> Finding:
    items = [f"{r.external_id}: {w}" for r in rows for w in (r.parse_warnings or [])]
    if items:
        return Finding("parser_warnings", WARN, "the parser flagged pages it did not fully understand", items)
    return Finding("parser_warnings", OK, "no parser warnings")


def check_revision_dates(rows, now: datetime) -> Finding:
    bad, nxt = [], (now.year + (now.month // 12), now.month % 12 + 1)
    for r in rows:
        if not r.revision_text:
            continue
        rev, ass = parse_month_year(r.revision_text), parse_month_year(r.assessed_on_text)
        if rev is None or ass is None:
            bad.append(f"{r.external_id}: cannot read dates (assessed {r.assessed_on_text!r}, "
                       f"revision {r.revision_text!r})")
        elif rev < ass:
            bad.append(f"{r.external_id}: revision {r.revision_text} is BEFORE assessment {r.assessed_on_text}")
        elif rev > nxt:
            bad.append(f"{r.external_id}: revision {r.revision_text} is in the future")
    if bad:
        return Finding("revision_dates", FAIL, "revision and assessment dates do not make sense", bad)
    return Finding("revision_dates", OK, "every revision falls after its assessment and not in the future")


def check_mapped_cars(db: Session, rows) -> Finding:
    by_id = {r.external_id: r for r in rows}
    fail, warn = [], []
    for slug, (brand, model) in BNCAP_TO_MODEL.items():
        r = by_id.get(slug)
        if r is None:
            warn.append(f"{slug}: no rating in the database (run ingestion, or the page was removed)")
        elif r.model_id is None:
            fail.append(f"{slug}: should link to {brand}/{model} but model_id is empty (car not seeded?)")
        elif (r.car_model.slug, r.car_model.brand.slug) != (model, brand):
            fail.append(f"{slug}: linked to {r.car_model.brand.slug}/{r.car_model.slug}, "
                        f"mapping says {brand}/{model}")
    if fail:
        return Finding("mapped_cars", FAIL, "a mapped car is linked to the wrong model, or to none", fail + warn)
    if warn:
        return Finding("mapped_cars", WARN, "mapped cars without a rating", warn)
    return Finding("mapped_cars", OK, f"all {len(BNCAP_TO_MODEL)} mapped cars have the right rating")


def check_discontinued(rows) -> Finding:
    gone = [r for r in rows if r.is_current is False]
    mapped = [f"{r.external_id}: {r.period_label} - {r.period_note or 'no note'}"
              for r in gone if r.external_id in BNCAP_TO_MODEL]
    if mapped:
        return Finding("discontinued", WARN,
                       "a car we list has a rating whose period has ended (do not show as current)", mapped)
    if gone:
        return Finding("discontinued", INFO, f"{len(gone)} discontinued rating(s), none of our listed cars",
                       [f"{r.external_id}: {r.period_label}" for r in gone])
    return Finding("discontinued", OK, "no discontinued ratings")


def check_unmapped(rows) -> Finding:
    un = sorted(r.external_id for r in rows if r.model_id is None)
    return Finding("unmapped", INFO, f"{len(un)} of {len(rows)} ratings are not linked to one of our cars", un)


def check_multiple_ratings(rows) -> Finding:
    counts: dict[int, list[str]] = {}
    for r in rows:
        if r.model_id is not None:
            counts.setdefault(r.model_id, []).append(r.external_id)
    many = [f"{', '.join(ids)}" for ids in counts.values() if len(ids) > 1]
    if many:
        return Finding("multiple_ratings", INFO, "models with more than one rating (variant decides which applies)", many)
    return Finding("multiple_ratings", OK, "each linked model has a single rating")


def check_staleness(rows, now: datetime, stale_days: int) -> Finding:
    """Rows re-checked recently, by a live OR an offline run (see check_live_freshness for live)."""
    if not rows:
        return Finding("staleness", FAIL, "there are no ratings at all (run ingestion)")
    cutoff = now - timedelta(days=stale_days)
    old = [f"{r.external_id}: last checked {r.last_checked_at:%Y-%m-%d}" for r in rows if r.last_checked_at < cutoff]
    if old:
        return Finding("staleness", WARN, f"{len(old)} rating(s) not re-checked for over {stale_days} days", old)
    return Finding("staleness", OK, f"every rating was re-checked in the last {stale_days} days")


LIVE_FULL, LIVE_INCREMENTAL, LIVE_PARTIAL = "bncap-live", "bncap-live-incremental", "bncap-live-partial"


def check_live_freshness(db: Session, now: datetime, live_days: int, full_days: int = 45) -> Finding:
    """When did we last verify against the REAL site? Offline re-parses never count, and a partial
    run (--limit / --new-only) does not verify the site. An incremental run (--since) counts, but
    it trusts the site's own modified dates, so a full refresh is still required now and then."""
    runs = db.scalars(select(models.IngestionRun)
                      .where(models.IngestionRun.source.in_([LIVE_FULL, LIVE_INCREMENTAL, LIVE_PARTIAL]))
                      .order_by(models.IngestionRun.id.desc())).all()

    def clean(r):
        return not r.aborted and r.failed == 0

    fresh = next((r for r in runs if r.source in (LIVE_FULL, LIVE_INCREMENTAL) and clean(r)
                  and r.started_at >= now - timedelta(days=live_days)), None)
    full = next((r for r in runs if r.source == LIVE_FULL and clean(r)), None)
    full_ok = full is not None and full.started_at >= now - timedelta(days=full_days)
    notes = []
    if runs and not clean(runs[0]):
        r = runs[0]
        why = "was aborted" if r.aborted else f"had {r.failed} failure(s)"
        notes.append(f"the most recent live attempt (run #{r.id}, {r.started_at:%Y-%m-%d}) {why}")
        notes += (r.notes or "").splitlines()[:2]
    if not runs and db.scalars(select(models.IngestionRun).where(models.IngestionRun.source == "bncap")).first():
        notes.append("older runs are not labelled live or offline, so they are ignored here")
    last_full = f"{full.started_at:%Y-%m-%d}" if full else "never"
    if fresh is not None and full_ok:
        kind = "full" if fresh.source == LIVE_FULL else "incremental"
        return Finding("live_freshness", OK, f"last clean live run: {fresh.started_at:%Y-%m-%d} "
                       f"(run #{fresh.id}, {kind}); last full refresh: {last_full}", notes)
    if fresh is not None:
        return Finding("live_freshness", WARN,
                       f"no full live refresh in the last {full_days} days (last: {last_full}). Incremental "
                       "runs trust the site's modified dates, so run a full one now and then", notes)
    last = next((f"{r.started_at:%Y-%m-%d}" for r in runs if r.source in (LIVE_FULL, LIVE_INCREMENTAL) and clean(r)), "never")
    return Finding("live_freshness", WARN,
                   f"no clean live run in the last {live_days} days (last clean: {last}). The data has not "
                   "been verified against the site since; offline re-parses and partial runs do not count", notes)


def check_last_run(db: Session) -> Finding:
    run = db.scalars(select(models.IngestionRun).order_by(models.IngestionRun.id.desc())).first()
    if run is None:
        return Finding("last_run", WARN, "ingestion has never been run")
    detail = f"run #{run.id} at {run.started_at:%Y-%m-%d %H:%M}: seen {run.seen}, created {run.created}, " \
             f"updated {run.updated}, unchanged {run.unchanged}, failed {run.failed}"
    if run.aborted:
        return Finding("last_run", WARN, "the latest ingestion run was aborted: " + detail,
                       (run.notes or "").splitlines()[:5])
    if run.failed:
        return Finding("last_run", WARN, "the latest ingestion run had failures: " + detail,
                       (run.notes or "").splitlines()[:5])
    return Finding("last_run", OK, "latest ingestion run was clean: " + detail)


def check_recent_changes(db: Session, now: datetime, days: int, score_jump: float = 1.0) -> Finding:
    since = now - timedelta(days=days)
    changes = db.scalars(select(models.RatingChange).where(models.RatingChange.changed_at >= since)
                         .order_by(models.RatingChange.id)).all()
    if not changes:
        return Finding("recent_changes", OK, f"no rating changed in the last {days} days")
    review, other = [], []
    for c in changes:
        line = f"{c.external_id}: {c.field} {c.old_value} -> {c.new_value}"
        big = False
        if c.field in ("adult_stars", "child_stars"):
            big = True
        elif c.field in ("aop_score", "cop_score"):
            try:
                big = abs(float(c.new_value) - float(c.old_value)) >= score_jump
            except (TypeError, ValueError):
                big = True
        (review if big else other).append(line)
    if review:
        return Finding("recent_changes", WARN,
                       f"stars or scores changed in the last {days} days: check against the official page",
                       review + other)
    return Finding("recent_changes", INFO, f"{len(other)} minor change(s) in the last {days} days", other)


def check_coverage(rows, expected: set[str] | None, note: str | None = None) -> Finding:
    if expected is None:
        return Finding("coverage", INFO, "skipped" + (f": {note}" if note else " (use --coverage or --expected-file)"))
    have = {r.external_id for r in rows}
    missing, extra = sorted(expected - have), sorted(have - expected)
    items = [f"on the site but not in our database: {s}" for s in missing] + \
            [f"in our database but no longer on the site: {s}" for s in extra]
    if items:
        return Finding("coverage", WARN, f"database and site differ ({len(missing)} new, {len(extra)} gone)", items)
    return Finding("coverage", OK, f"database matches the site's list ({len(expected)} pages)")


# ---------------------------------------------------------------- running and reporting

def run_audit(db: Session, *, now: datetime | None = None, expected: set[str] | None = None,
              coverage_note: str | None = None, stale_days: int = 14, change_days: int = 30,
              live_days: int = 14, full_days: int = 45) -> list[Finding]:
    now = now or utcnow()
    rows = db.scalars(select(models.SafetyRating).where(models.SafetyRating.agency == "BNCAP")
                      .order_by(models.SafetyRating.external_id)).all()
    return [
        check_staleness(rows, now, stale_days),
        check_live_freshness(db, now, live_days, full_days),
        check_stars_vs_scores(rows),
        check_revision_dates(rows, now),
        check_mapped_cars(db, rows),
        check_parser_warnings(rows),
        check_discontinued(rows),
        check_last_run(db),
        check_recent_changes(db, now, change_days),
        check_coverage(rows, expected, coverage_note),
        check_multiple_ratings(rows),
        check_unmapped(rows),
    ]


def exit_code(findings: list[Finding], strict: bool = False) -> int:
    worst = max((_RANK[f.severity] for f in findings), default=0)
    return 1 if worst >= _RANK[FAIL] or (strict and worst >= _RANK[WARN]) else 0


def format_report(findings: list[Finding], *, strict: bool = False, max_items: int = 8) -> str:
    out = []
    for f in findings:
        out.append(f"[{f.severity:<4}] {f.check}: {f.message}")
        for item in f.items[:max_items]:
            out.append(f"         - {item}")
        if len(f.items) > max_items:
            out.append(f"         ... and {len(f.items) - max_items} more")
    counts = {s: sum(1 for f in findings if f.severity == s) for s in (FAIL, WARN, INFO, OK)}
    verdict = "FAIL" if exit_code(findings, strict) else "PASS"
    out.append(f"\nRESULT: {verdict}  ({counts[FAIL]} fail, {counts[WARN]} warn, {counts[INFO]} info, "
               f"{counts[OK]} ok){'  [strict]' if strict else ''}")
    return "\n".join(out)


def _expected_from_file(path: str) -> set[str]:
    slugs = set()
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#"):
            slugs.add(slug_from_url(line) or line.strip("/"))
    return slugs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit the Bharat NCAP ratings in the database.")
    ap.add_argument("--strict", action="store_true", help="WARN findings fail the run too")
    ap.add_argument("--json", action="store_true", help="print findings as JSON")
    ap.add_argument("--coverage", action="store_true",
                    help="compare against bncap.in's sitemap (needs env BNCAP_BOT_CONTACT)")
    ap.add_argument("--expected-file", help="text file of vehicle URLs or slugs to compare against")
    ap.add_argument("--stale-days", type=int, default=14)
    ap.add_argument("--change-days", type=int, default=30)
    ap.add_argument("--full-days", type=int, default=45,
                    help="warn if there was no FULL live refresh in this many days")
    ap.add_argument("--live-days", type=int, default=14,
                    help="warn if there was no clean live ingestion in this many days")
    a = ap.parse_args(argv)

    expected = note = None
    if a.expected_file:
        expected = _expected_from_file(a.expected_file)
    elif a.coverage:
        from .ingest import FetchError, HttpFetcher, discover
        contact = os.getenv("BNCAP_BOT_CONTACT", "")
        if not contact:
            ap.error("--coverage needs env BNCAP_BOT_CONTACT (your email or website)")
        try:
            expected = {slug_from_url(u) for u in discover(HttpFetcher(contact, delay=3.0))}
        except FetchError as e:      # the site being down is not a data problem
            note = f"site unreachable, so not compared ({e})"

    from ..db import Base, SessionLocal, engine
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        findings = run_audit(db, expected=expected, coverage_note=note,
                             stale_days=a.stale_days, change_days=a.change_days, live_days=a.live_days, full_days=a.full_days)
    print(json.dumps([asdict(f) for f in findings], indent=1) if a.json
          else format_report(findings, strict=a.strict))
    return exit_code(findings, a.strict)


if __name__ == "__main__":
    sys.exit(main())
