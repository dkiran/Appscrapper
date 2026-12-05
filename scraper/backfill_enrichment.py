"""Rate-limited backfill of rating / rating_count / icon_url / last_updated on apps.

Never blocks the main scrape loop. Resumable via apps_enrichment_state.
Caps daily volume so backfill ≤ BACKFILL_MAX_FRACTION of estimated normal detail fetches.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone

from . import db
from .run import to_row

log = logging.getLogger("playstore.backfill")

DEFAULT_DELAY_SECONDS = 2.0
DEFAULT_DAILY_BATCH = 400
DEFAULT_MAX_FRACTION = 0.2


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def _day_key(now=None):
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%d")


def _needs_enrichment_sql():
    return (
        "WHERE COALESCE(url, '') <> '' AND ("
        "COALESCE(rating, '') = '' OR COALESCE(rating_count, '') = '' OR "
        "COALESCE(icon_url, '') = '' OR COALESCE(last_updated, '') = '')"
    )


def count_missing(conn):
    row = conn.execute(f"SELECT COUNT(*) AS n FROM apps {_needs_enrichment_sql()}").fetchone()
    return int(row["n"] if row else 0)


def estimate_daily_detail_budget(cfg):
    """Estimate how many detail fetches a normal scrape day can do, then take a fraction."""
    delay = float(cfg.get("delay_seconds") or 5)
    # ~continuous scrape working hours heuristic: 12h of detail pacing.
    estimated = int((12 * 3600) / max(delay, 1.0))
    fraction = _env_float("BACKFILL_MAX_FRACTION", cfg.get("backfill_max_fraction", DEFAULT_MAX_FRACTION))
    fraction = max(0.01, min(fraction, 0.2))
    daily_cap = max(1, int(estimated * fraction))
    batch = _env_int("BACKFILL_DAILY_BATCH", cfg.get("backfill_daily_batch", DEFAULT_DAILY_BATCH))
    return min(batch, daily_cap)


def _load_state(conn):
    row = conn.execute("SELECT * FROM apps_enrichment_state WHERE id = 1").fetchone()
    if not row:
        conn.execute(
            "INSERT INTO apps_enrichment_state (id, last_package, updated_at, filled_today, day_key, total_filled) "
            "VALUES (1, NULL, NULL, 0, NULL, 0)"
        )
        conn.commit()
        row = conn.execute("SELECT * FROM apps_enrichment_state WHERE id = 1").fetchone()
    return dict(row) if not hasattr(row, "keys") else {k: row[k] for k in row.keys()}


def _save_state(conn, *, last_package, filled_today, day_key, total_filled):
    conn.execute(
        "UPDATE apps_enrichment_state SET last_package=?, updated_at=?, filled_today=?, day_key=?, total_filled=? "
        "WHERE id = 1",
        (last_package, db.now(), int(filled_today), day_key, int(total_filled)),
    )
    conn.commit()


def pending_rows(conn, after_package=None, limit=100):
    sql = (
        f"SELECT package, crawl_region, url FROM apps {_needs_enrichment_sql()} "
    )
    params = []
    if after_package:
        sql += " AND package > ?"
        params.append(after_package)
    sql += " ORDER BY package LIMIT ?"
    params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def backfill_enrichment(cfg, conn, fetcher, *, dry_run=False, limit=None):
    """Fill missing enrichment fields for a daily batch. Returns summary dict."""
    delay = _env_float("BACKFILL_DELAY_SECONDS", cfg.get("backfill_delay_seconds", DEFAULT_DELAY_SECONDS))
    delay = max(2.0, delay)  # never faster than 1 req / 2s by default floor
    daily_budget = estimate_daily_detail_budget(cfg)
    if limit is not None:
        daily_budget = min(daily_budget, int(limit))

    state = _load_state(conn)
    today = _day_key()
    filled_today = int(state.get("filled_today") or 0)
    if state.get("day_key") != today:
        filled_today = 0
    remaining = max(0, daily_budget - filled_today)
    missing = count_missing(conn)

    summary = {
        "missing": missing,
        "daily_budget": daily_budget,
        "filled_today_before": filled_today,
        "remaining": remaining,
        "filled": 0,
        "errors": 0,
        "dry_run": dry_run,
        "delay_seconds": delay,
    }
    if remaining <= 0:
        log.info("backfill: daily budget exhausted (%s)", daily_budget)
        return summary
    if missing <= 0:
        log.info("backfill: nothing missing")
        return summary

    cursor = state.get("last_package")
    lang = cfg.get("lang") or "en"
    filled = 0
    total_filled = int(state.get("total_filled") or 0)

    while filled < remaining:
        batch = pending_rows(conn, after_package=cursor, limit=min(50, remaining - filled))
        if not batch:
            # wrap around once
            if cursor:
                cursor = None
                continue
            break
        for row in batch:
            package = row["package"]
            region = (row["crawl_region"] or "us").lower()
            cursor = package
            if dry_run:
                filled += 1
                continue
            try:
                details = fetcher.details(package, region, lang)
                mapped = to_row(package, details, region)
                conn.execute(
                    "UPDATE apps SET rating=?, rating_count=?, icon_url=?, last_updated=?, fetched_at=? "
                    "WHERE package=?",
                    (
                        mapped["rating"],
                        mapped["rating_count"],
                        mapped["icon_url"],
                        mapped["last_updated"],
                        db.now(),
                        package,
                    ),
                )
                conn.commit()
                filled += 1
                total_filled += 1
            except Exception as exc:
                summary["errors"] += 1
                log.warning("backfill failed %s: %s", package, exc)
            time.sleep(delay)
            if filled >= remaining:
                break
        _save_state(
            conn,
            last_package=cursor,
            filled_today=filled_today + filled,
            day_key=today,
            total_filled=total_filled,
        )

    summary["filled"] = filled
    summary["filled_today_after"] = filled_today + filled
    log.info("backfill summary: %s", summary)
    return summary
