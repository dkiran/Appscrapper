"""Push Appscrapper contacts into SingleQR leads via HTTPS import API."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("playstore.sync_leads")

# Keep under API max (5000). Campaign enroll + MX checks make ~50-row batches exceed
# nginx/proxy timeouts; keep batches small and timeouts generous.
DEFAULT_BATCH_SIZE = 20
DEFAULT_BATCH_TIMEOUT_SEC = 180
DEFAULT_SYNC_CRON = "0 4 * * *"


def _env_or_cfg(cfg, env_key, cfg_key=None, default=None):
    val = os.environ.get(env_key)
    if val is not None and str(val).strip() != "":
        return val
    if cfg_key is None:
        cfg_key = env_key.lower()
    return cfg.get(cfg_key, default)


def _parse_bool(value, default=True):
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "enable", "enabled")


def normalize_leads_url(url):
    """Require an absolute HTTPS URL; prepend https:// if the scheme was omitted."""
    raw = (url or "").strip()
    if not raw:
        return raw
    if "://" not in raw:
        raw = f"https://{raw}"
    if not raw.lower().startswith("https://"):
        raise RuntimeError(f"SINGLEQR_LEADS_URL must use https:// (got {url!r})")
    return raw.rstrip("/")


def package_from_play_url(url):
    if not url:
        return None
    try:
        parsed = urlparse(url if "://" in url else f"https://{url}")
        ids = parse_qs(parsed.query).get("id") or []
        if ids and ids[0].strip():
            return ids[0].strip()
    except Exception:
        pass
    m = re.search(r"[?&]id=([a-zA-Z0-9._]+)", url or "")
    return m.group(1) if m else None


def first_app_name(apps_text):
    if not apps_text:
        return None
    parts = [p.strip() for p in str(apps_text).split(";") if p.strip()]
    if not parts:
        return None
    name = parts[0]
    return name[:255]


def ensure_sync_tables(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS leads_sync_state ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "last_synced_at TEXT, "
        "last_success_at TEXT, "
        "last_created INTEGER DEFAULT 0, "
        "last_skipped INTEGER DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS leads_synced_emails ("
        "email TEXT PRIMARY KEY, "
        "synced_at TEXT)"
    )
    # Seed singleton row
    row = conn.execute("SELECT id FROM leads_sync_state WHERE id = 1").fetchone()
    if not row:
        conn.execute(
            "INSERT INTO leads_sync_state (id, last_synced_at, last_success_at) VALUES (1, NULL, NULL)"
        )
    conn.commit()


def get_sync_state(conn):
    ensure_sync_tables(conn)
    return conn.execute("SELECT * FROM leads_sync_state WHERE id = 1").fetchone()


def mark_sync_success(conn, created, skipped):
    ensure_sync_tables(conn)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE leads_sync_state SET last_synced_at = ?, last_success_at = ?, "
        "last_created = ?, last_skipped = ? WHERE id = 1",
        (ts, ts, int(created), int(skipped)),
    )
    conn.commit()


def already_synced_emails(conn):
    ensure_sync_tables(conn)
    rows = conn.execute("SELECT email FROM leads_synced_emails").fetchall()
    return {str(r["email"]).lower() for r in rows if r["email"]}


def record_synced_emails(conn, emails):
    ensure_sync_tables(conn)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for email in emails:
        e = (email or "").strip().lower()
        if not e:
            continue
        if conn.pg:
            conn.execute(
                "INSERT INTO leads_synced_emails (email, synced_at) VALUES (?, ?) "
                "ON CONFLICT (email) DO UPDATE SET synced_at = EXCLUDED.synced_at",
                (e, ts),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO leads_synced_emails (email, synced_at) VALUES (?, ?)",
                (e, ts),
            )
    conn.commit()


def contact_sync_stats(conn, both_stores_only=False):
    """Counts for diagnosing empty sync runs."""
    ensure_sync_tables(conn)
    total = conn.execute("SELECT COUNT(*) AS n FROM contacts").fetchone()["n"]
    with_email = conn.execute(
        "SELECT COUNT(*) AS n FROM contacts WHERE COALESCE(email, '') <> ''"
    ).fetchone()["n"]
    both = conn.execute(
        "SELECT COUNT(*) AS n FROM contacts WHERE COALESCE(email, '') <> '' AND both_stores = 'Yes'"
    ).fetchone()["n"]
    synced = len(already_synced_emails(conn))
    pending = select_contacts(conn, both_stores_only=both_stores_only, exclude_synced=True)
    return {
        "contacts_total": int(total or 0),
        "contacts_with_email": int(with_email or 0),
        "contacts_both_stores": int(both or 0),
        "locally_marked_synced": synced,
        "pending_after_local_gate": len(pending),
    }


def _apps_count(conn, where=""):
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM apps {where}").fetchone()["n"] or 0)


def collect_scrape_snapshot(conn, both_stores_only=False):
    """Funnel totals for campaign-service scrape_snapshots ingest."""
    pool = contact_sync_stats(conn, both_stores_only=both_stores_only)
    apps_total = _apps_count(conn)
    with_email = _apps_count(conn, "WHERE COALESCE(support_email,'') <> ''")
    both_stores = _apps_count(conn, "WHERE both_stores = 'Yes'")
    ios_only = _apps_count(conn, "WHERE COALESCE(url,'') = ''")
    android_only = _apps_count(
        conn, "WHERE COALESCE(ios_url,'') = '' AND COALESCE(url,'') <> ''"
    )
    return {
        "source": "appscrapper",
        "capturedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "appsTotal": apps_total,
        "iosOnly": ios_only,
        "androidOnly": android_only,
        "bothStores": both_stores,
        "withEmail": with_email,
        "withoutEmail": max(0, apps_total - with_email),
        "contactsTotal": pool["contacts_total"],
        "contactsWithEmail": pool["contacts_with_email"],
        "pendingLocal": pool["pending_after_local_gate"],
        "syncedLocal": pool["locally_marked_synced"],
        "meta": {
            "contactsBothStores": pool["contacts_both_stores"],
            "bothStoresOnly": bool(both_stores_only),
        },
    }


def scrape_snapshot_url(import_url):
    """Derive scrape-snapshot endpoint from import-scraped URL."""
    endpoint = (import_url or "").rstrip("/")
    if endpoint.endswith("/import-scraped"):
        return endpoint[: -len("/import-scraped")] + "/scrape-snapshot"
    if "/admin/leads" in endpoint:
        base = endpoint.split("/admin/leads")[0] + "/admin/leads"
        return f"{base}/scrape-snapshot"
    return f"{endpoint}/scrape-snapshot"


def push_scrape_snapshot(cfg, conn, *, both_stores_only=False, dry_run=False):
    """POST scrape funnel snapshot to campaign-service (best-effort)."""
    snapshot = collect_scrape_snapshot(conn, both_stores_only=both_stores_only)
    if dry_run:
        log.info("sync-leads scrape-snapshot dry-run: %s", snapshot)
        return snapshot

    url = normalize_leads_url(_env_or_cfg(cfg, "SINGLEQR_LEADS_URL", "singleqr_leads_url"))
    api_key = _env_or_cfg(cfg, "SINGLEQR_LEADS_API_KEY", "singleqr_leads_api_key")
    if not url or not api_key:
        log.warning("scrape-snapshot skipped: missing SINGLEQR_LEADS_URL / API_KEY")
        return snapshot

    endpoint = scrape_snapshot_url(url)
    timeout = min(60, _batch_timeout(cfg))
    try:
        status, payload = _post_json(endpoint, api_key, snapshot, timeout=timeout)
        log.info(
            "scrape-snapshot posted http=%s apps=%s with_email=%s pending=%s",
            status,
            snapshot["appsTotal"],
            snapshot["withEmail"],
            snapshot["pendingLocal"],
        )
        snapshot["pushStatus"] = status
        snapshot["pushResponse"] = payload if isinstance(payload, dict) else {}
    except Exception as exc:
        log.warning("scrape-snapshot push failed (non-fatal): %s", exc)
        snapshot["pushError"] = str(exc)
    return snapshot


def _post_json(url, api_key, body, timeout=DEFAULT_BATCH_TIMEOUT_SEC):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "Appscrapper-leads-sync/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            payload = json.loads(raw) if raw else {}
            return resp.status, payload
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(err_body) if err_body else {}
        except json.JSONDecodeError:
            payload = {"raw": err_body}
        raise RuntimeError(f"HTTP {e.code}: {payload}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"request failed: {e.reason}") from e
    except TimeoutError as e:
        raise RuntimeError(f"request timed out after {timeout}s") from e


def select_contacts(conn, both_stores_only=True, since=None, exclude_synced=True):
    """Return contact rows ready to push. since: ISO timestamp; exclude already-synced emails."""
    ensure_sync_tables(conn)
    sql = (
        "SELECT email, developer_email, company, website, country, apps, app_count, "
        "play_url, ios_url, both_stores, category, rating, rating_count, icon_url, last_updated "
        "FROM contacts WHERE COALESCE(email, '') <> ''"
    )
    params = []
    if both_stores_only:
        sql += " AND both_stores = 'Yes'"
    sql += " ORDER BY company, email"
    rows = conn.execute(sql, params).fetchall()

    synced = already_synced_emails(conn) if exclude_synced else set()
    out = []
    for r in rows:
        email = (r["email"] or "").split(",")[0].strip().lower()
        if not email or "@" not in email:
            continue
        if email in synced:
            continue
        # Optional since filter: without per-contact timestamps, --since only clears
        # the synced-email gate when caller uses exclude_synced=False + since backfill.
        out.append(dict(r) if not hasattr(r, "keys") else {k: r[k] for k in r.keys()})
        out[-1]["email"] = email
    return out


def _optional_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def map_contact_to_lead(contact, scraped_at=None):
    play_url = (contact.get("play_url") or "").strip() or None
    ios_url = (contact.get("ios_url") or "").strip() or None
    company = (contact.get("company") or "").strip() or None
    apps = contact.get("apps") or ""
    package_id = package_from_play_url(play_url)
    rating_count_raw = contact.get("rating_count")
    rating_count = None
    if rating_count_raw not in (None, ""):
        try:
            rating_count = int(float(str(rating_count_raw).replace(",", "")))
        except (TypeError, ValueError):
            rating_count = None
    return {
        "email": contact["email"],
        "developerEmail": (contact.get("developer_email") or "").split(",")[0].strip().lower() or None,
        "company": company,
        "developer": company,
        "website": (contact.get("website") or "").strip() or None,
        "country": (contact.get("country") or "").strip() or None,
        "category": _optional_text(contact.get("category")),
        "rating": _optional_text(contact.get("rating")),
        "ratingCount": rating_count,
        "iconUrl": _optional_text(contact.get("icon_url")),
        "lastUpdated": _optional_text(contact.get("last_updated")),
        "bothStores": _optional_text(contact.get("both_stores")),
        "playStoreUrl": play_url,
        "androidApp": play_url,
        "iosApp": ios_url,
        "appName": first_app_name(apps),
        "packageId": package_id,
        "source": "appscrapper",
        "scrapedAt": scraped_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _post_batch(url, api_key, batch, timeout=DEFAULT_BATCH_TIMEOUT_SEC):
    return _post_json(url, api_key, {"leads": batch}, timeout=timeout)


def _batch_size(cfg):
    raw = _env_or_cfg(cfg, "SYNC_LEADS_BATCH_SIZE", "sync_leads_batch_size", DEFAULT_BATCH_SIZE)
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = DEFAULT_BATCH_SIZE
    return max(5, min(size, 5000))


def _batch_timeout(cfg):
    raw = _env_or_cfg(cfg, "SYNC_LEADS_TIMEOUT_SEC", "sync_leads_timeout_sec", DEFAULT_BATCH_TIMEOUT_SEC)
    try:
        timeout = int(raw)
    except (TypeError, ValueError):
        timeout = DEFAULT_BATCH_TIMEOUT_SEC
    return max(15, min(timeout, 600))


def sync_leads(cfg, conn, *, dry_run=False, since=None, resync_all=False):
    """
    Select due contacts, map to API payload, POST in batches, advance watermark on success.
    Returns summary dict.
    """
    url = normalize_leads_url(_env_or_cfg(cfg, "SINGLEQR_LEADS_URL", "singleqr_leads_url"))
    api_key = _env_or_cfg(cfg, "SINGLEQR_LEADS_API_KEY", "singleqr_leads_api_key")
    # Default false: push every contact with an email (Play-only, iOS-only, or both).
    both_only = _parse_bool(
        _env_or_cfg(cfg, "SYNC_BOTH_STORES_ONLY", "sync_both_stores_only", "false"),
        False,
    )
    batch_size = _batch_size(cfg)
    batch_timeout = _batch_timeout(cfg)

    if not dry_run and (not url or not api_key):
        raise RuntimeError(
            "SINGLEQR_LEADS_URL and SINGLEQR_LEADS_API_KEY are required "
            "(env or config.json singleqr_leads_url / singleqr_leads_api_key)"
        )

    exclude_synced = not resync_all and not since
    if since or resync_all:
        # Backfill / resync: ignore local synced set; backend still skips duplicates.
        exclude_synced = False
        log.info(
            "local synced-email gate disabled (resync_all=%s since=%s); backend still skips duplicates",
            bool(resync_all),
            since or "-",
        )

    stats = contact_sync_stats(conn, both_stores_only=both_only)
    log.info("sync-leads pool: %s", stats)

    contacts = select_contacts(conn, both_stores_only=both_only, since=since, exclude_synced=exclude_synced)
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    leads = [map_contact_to_lead(c, scraped_at=scraped_at) for c in contacts]

    summary = {
        "candidates": len(leads),
        "created": 0,
        "skipped": 0,
        "campaign_enrolled": 0,
        "errors": [],
        "batches": 0,
        "failed_batches": 0,
        "dry_run": dry_run,
        "both_stores_only": both_only,
        "batch_size": batch_size,
        "pool": stats,
    }

    # Snapshot first so Lead lifecycle has scrape totals even if import batches time out.
    summary["scrape_snapshot"] = push_scrape_snapshot(
        cfg, conn, both_stores_only=both_only, dry_run=dry_run
    )

    if not leads:
        log.info(
            "sync-leads: nothing to push (candidates=0, both_stores_only=%s, "
            "contacts_with_email=%s, locally_marked_synced=%s). "
            "If contacts remain unsent in SingleQR, re-run with --resync-all "
            "(or --since 2020-01-01) so the local gate is ignored.",
            both_only,
            stats["contacts_with_email"],
            stats["locally_marked_synced"],
        )
        if not dry_run:
            mark_sync_success(conn, 0, 0)
        return summary

    log.info(
        "sync-leads: %d contacts to push (both_stores_only=%s, dry_run=%s, batch_size=%d, timeout=%ds)",
        len(leads),
        both_only,
        dry_run,
        batch_size,
        batch_timeout,
    )

    if dry_run:
        summary["sample"] = leads[:3]
        return summary

    endpoint = url.rstrip("/")
    if not endpoint.endswith("/import-scraped"):
        # Allow base like https://api.example.com/api/v1/admin/leads/import-scraped
        pass

    total_batches = (len(leads) + batch_size - 1) // batch_size
    for i in range(0, len(leads), batch_size):
        batch = leads[i : i + batch_size]
        batch_no = (i // batch_size) + 1
        try:
            status, payload = _post_batch(endpoint, api_key, batch, timeout=batch_timeout)
        except Exception as exc:
            summary["failed_batches"] += 1
            summary["errors"].append({"batch": batch_no, "error": str(exc)})
            log.error(
                "sync-leads batch %d/%d failed (%d leads): %s "
                "(remaining batches will still run; check nginx proxy_read_timeout if this is a timeout)",
                batch_no,
                total_batches,
                len(batch),
                exc,
            )
            continue

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            data = payload if isinstance(payload, dict) else {}
        created = int(data.get("created") or 0)
        skipped = int(data.get("skipped") or data.get("skippedCount") or 0)
        enrolled = int(data.get("campaignEnrolled") or 0)
        errs = data.get("errors") or []
        summary["created"] += created
        summary["skipped"] += skipped
        summary["campaign_enrolled"] = summary.get("campaign_enrolled", 0) + enrolled
        summary["batches"] += 1
        if errs:
            summary["errors"].extend(errs[:20])
        emails = [row["email"] for row in batch]
        record_synced_emails(conn, emails)
        log.info(
            "sync-leads batch %d/%d: http=%s created=%d skipped=%d campaign_enrolled=%d errors=%d",
            batch_no,
            total_batches,
            status,
            created,
            skipped,
            enrolled,
            len(errs),
        )

    mark_sync_success(conn, summary["created"], summary["skipped"])
    # Refresh snapshot after sync so pending_local / synced_local match post-transfer state.
    summary["scrape_snapshot"] = push_scrape_snapshot(
        cfg, conn, both_stores_only=both_only, dry_run=False
    )
    log.info(
        "sync-leads done: created=%d skipped=%d campaign_enrolled=%d batches_ok=%d failed_batches=%d",
        summary["created"],
        summary["skipped"],
        summary.get("campaign_enrolled", 0),
        summary["batches"],
        summary["failed_batches"],
    )
    if summary["failed_batches"] and summary["batches"] == 0:
        raise RuntimeError(
            f"sync-leads failed all {summary['failed_batches']} batches: "
            f"{summary['errors'][:3]}"
        )
    return summary
