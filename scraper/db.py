"""Storage: PostgreSQL when given a postgres:// URL, otherwise a local SQLite file. SQL uses ? placeholders."""
import csv
import os
import sqlite3
from datetime import datetime, timezone

CSV_COLUMNS = ["Email", "App", "Company", "Website", "Category",
               "Play Store URL", "Developer email", "Developer address", "Country",
               "App Store URL", "iOS match", "Both Stores"]
CONTACT_COLUMNS = ["Email", "Developer email", "Company", "Website", "Country", "Apps", "App count",
                   "Play Store URL", "App Store URL", "Both Stores"]

APP_COLUMNS = {"app": "TEXT", "company": "TEXT", "website": "TEXT", "category": "TEXT", "url": "TEXT",
               "support_email": "TEXT", "developer_email": "TEXT", "developer_address": "TEXT",
               "country": "TEXT", "crawl_region": "TEXT", "fetched_at": "TEXT",
               "ios_url": "TEXT", "ios_match": "TEXT", "both_stores": "TEXT",
               "rating": "TEXT", "rating_count": "TEXT", "icon_url": "TEXT", "last_updated": "TEXT"}
CONTACT_EXTRA_COLUMNS = {
    "category": "TEXT",
    "rating": "TEXT",
    "rating_count": "TEXT",
    "icon_url": "TEXT",
    "last_updated": "TEXT",
}
SCHEMA = [
    "CREATE TABLE IF NOT EXISTS apps (package TEXT PRIMARY KEY, " + ", ".join(f"{k} {v}" for k, v in APP_COLUMNS.items()) + ")",
    "CREATE TABLE IF NOT EXISTS searches (term TEXT, country TEXT, done_at TEXT, attempts INTEGER DEFAULT 0, PRIMARY KEY (term, country))",
    "CREATE TABLE IF NOT EXISTS contacts (email TEXT, developer_email TEXT, company TEXT, website TEXT, country TEXT, "
    "apps TEXT, app_count INTEGER, play_url TEXT, ios_url TEXT, both_stores TEXT, "
    "category TEXT, rating TEXT, rating_count TEXT, icon_url TEXT, last_updated TEXT)",
    "CREATE INDEX IF NOT EXISTS apps_both_idx ON apps (both_stores)",
]


class Conn:
    def __init__(self, raw, pg):
        self.raw, self.pg = raw, pg

    def execute(self, sql, params=()):
        if self.pg:
            return self.raw.execute(sql.replace("?", "%s"), tuple(params) or None)
        return self.raw.execute(sql, params)

    def commit(self):
        self.raw.commit()

    def close(self):
        self.raw.close()

    def columns(self, table):
        if self.pg:
            rows = self.execute("SELECT column_name AS name FROM information_schema.columns "
                                "WHERE table_name = ? AND table_schema = current_schema()", (table,))
        else:
            rows = self.execute(f"PRAGMA table_info({table})")
        return {r["name"] for r in rows}


def is_postgres(target):
    return str(target).startswith(("postgres://", "postgresql://"))


def connect(target):
    """target: postgres:// URL or a SQLite file path."""
    if is_postgres(target):
        import psycopg
        from psycopg.rows import dict_row
        conn = Conn(psycopg.connect(target, row_factory=dict_row), True)
    else:
        d = os.path.dirname(target)
        if d:
            os.makedirs(d, exist_ok=True)
        raw = sqlite3.connect(target, timeout=30)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA journal_mode=WAL")  # lets the dashboard read while the scraper writes
        conn = Conn(raw, False)
    _ensure_schema(conn)
    conn.commit()
    return conn


def _has_index(conn, name):
    if conn.pg:
        q = "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = ?"
    else:
        q = "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?"
    return conn.execute(q, (name,)).fetchone() is not None


def _ensure_schema(conn):
    """Create or migrate tables, doing work only when something is actually missing. Every statement that
    takes a table lock (CREATE INDEX even with IF NOT EXISTS, ALTER, bulk UPDATE) is skipped when not needed,
    and one connection at a time runs this, so many short-lived connections (dashboard requests, the log
    writer) can't deadlock with the scraper's writes."""
    if conn.pg:
        conn.execute("SELECT pg_advisory_xact_lock(727272)")  # released at commit
    pk = "BIGSERIAL PRIMARY KEY" if conn.pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    tables = {"apps": SCHEMA[0], "searches": SCHEMA[1], "contacts": SCHEMA[2],
              "logs": f"CREATE TABLE IF NOT EXISTS logs (id {pk}, ts TEXT, level TEXT, message TEXT)"}
    for name, ddl in tables.items():
        if not conn.columns(name):
            conn.execute(ddl)
    cols = conn.columns("apps")
    if "support_email" not in cols:  # very old DB: developer_email used to hold the support email
        conn.execute("ALTER TABLE apps ADD COLUMN support_email TEXT")
        conn.execute("UPDATE apps SET support_email = developer_email, developer_email = ''")
    for col, typ in APP_COLUMNS.items():
        if col not in cols:
            conn.execute(f"ALTER TABLE apps ADD COLUMN {col} {typ}")
    contact_cols = conn.columns("contacts")
    for col, typ in CONTACT_EXTRA_COLUMNS.items():
        if col not in contact_cols:
            conn.execute(f"ALTER TABLE contacts ADD COLUMN {col} {typ}")
    if "attempts" not in conn.columns("searches"):
        conn.execute("ALTER TABLE searches ADD COLUMN attempts INTEGER DEFAULT 0")
    # Resumable enrichment backfill cursor (singleton row id=1).
    if not conn.columns("apps_enrichment_state"):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS apps_enrichment_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), last_package TEXT, updated_at TEXT, "
            "filled_today INTEGER DEFAULT 0, day_key TEXT, total_filled INTEGER DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO apps_enrichment_state (id, last_package, updated_at, filled_today, day_key, total_filled) "
            "VALUES (1, NULL, NULL, 0, NULL, 0)"
        )
    if conn.execute("SELECT 1 FROM apps WHERE both_stores IS NULL LIMIT 1").fetchone():
        conn.execute("UPDATE apps SET both_stores = CASE WHEN COALESCE(url,'') <> '' AND COALESCE(ios_url,'') <> '' "
                     "THEN 'Yes' ELSE 'No' END WHERE both_stores IS NULL")
    if not _has_index(conn, "apps_both_idx"):
        conn.execute(SCHEMA[3])


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _both(url, ios_url):
    return "Yes" if (url and ios_url) else "No"


def upsert(conn, row):
    row = dict(row)
    if "ios_url" in row or "url" in row:
        row["both_stores"] = _both(row.get("url"), row.get("ios_url"))
    cols = list(row)
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "package")
    conn.execute(
        f"INSERT INTO apps ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
        f"ON CONFLICT(package) DO UPDATE SET {updates}", [row[c] for c in cols])
    conn.commit()


def known_packages(conn, refresh_after_days=None):
    """Packages that must not be fetched again. With refresh_after_days unset, that is every stored app."""
    if not refresh_after_days:
        return {r["package"] for r in conn.execute("SELECT package FROM apps")}
    cutoff = datetime.now(timezone.utc).timestamp() - refresh_after_days * 86400
    out = set()
    for r in conn.execute("SELECT package, fetched_at FROM apps"):
        try:
            if datetime.fromisoformat(r["fetched_at"]).timestamp() >= cutoff:
                out.add(r["package"])
        except (TypeError, ValueError):
            pass
    return out


def searches_state(conn):
    """{(term, country): done_at ISO string, or '' if never completed}"""
    return {(r["term"], r["country"]): r["done_at"] or ""
            for r in conn.execute("SELECT term, country, done_at FROM searches")}


def _put_search(conn, term, country, done_at, attempts):
    conn.execute("INSERT INTO searches (term, country, done_at, attempts) VALUES (?,?,?,?) "
                 "ON CONFLICT(term, country) DO UPDATE SET done_at=excluded.done_at, attempts=excluded.attempts",
                 (term, country, done_at, attempts))
    conn.commit()


def mark_search_done(conn, term, country):
    _put_search(conn, term, country, now(), 0)


def search_failed(conn, term, country, max_attempts=3):
    """Count a failed search; after max_attempts it is treated as done (retried after the repeat window)
    so a country Play doesn't serve can't be retried every run forever."""
    r = conn.execute("SELECT attempts FROM searches WHERE term=? AND country=?", (term, country)).fetchone()
    attempts = ((r["attempts"] or 0) if r else 0) + 1
    if attempts >= max_attempts:
        mark_search_done(conn, term, country)
        return True
    _put_search(conn, term, country, "", attempts)
    return False


def pending_ios(conn, limit=None):
    """Stored apps whose App Store check never ran or failed. limit=None = no cap."""
    sql = ("SELECT package, app, company, website, crawl_region FROM apps "
           "WHERE ios_match IS NULL OR ios_match = 'unchecked'")
    if limit:
        return conn.execute(sql + " LIMIT ?", (int(limit),)).fetchall()
    return conn.execute(sql).fetchall()


def set_ios(conn, package, url, match):
    conn.execute("UPDATE apps SET ios_url=?, ios_match=?, both_stores=CASE WHEN COALESCE(url,'') <> '' "
                 "AND COALESCE(?,'') <> '' THEN 'Yes' ELSE 'No' END WHERE package=?", (url, match, url, package))
    conn.commit()


def pending_resolve(conn, limit=None, unreadable_retry_days=None):
    """App Store apps with no same-ID Android app, those with a website first (best for confirming a match).
    limit=None = no cap.
    When unreadable_retry_days is set, also re-queue resolve-unreadable rows whose match was
    stamped at least that many days ago (Play HTML parse failures are often transient)."""
    params = []
    if unreadable_retry_days:
        cutoff = datetime.now(timezone.utc).timestamp() - float(unreadable_retry_days) * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        where = (
            "(ios_match = 'ios-only' OR "
            "(ios_match = 'resolve-unreadable' AND COALESCE(fetched_at, '') <= ?))"
        )
        params.append(cutoff_iso)
    else:
        where = "ios_match = 'ios-only'"
    sql = (
        "SELECT package, app, company, website, ios_url, crawl_region FROM apps "
        f"WHERE {where} ORDER BY CASE WHEN ios_match = 'ios-only' THEN 0 ELSE 1 END, "
        "CASE WHEN COALESCE(website,'') <> '' THEN 0 ELSE 1 END, fetched_at"
    )
    if limit:
        return conn.execute(sql + " LIMIT ?", tuple(params) + (int(limit),)).fetchall()
    return conn.execute(sql, tuple(params)).fetchall()


def set_match(conn, package, match):
    # Stamp fetched_at so resolve-unreadable can be retried after N days.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE apps SET ios_match=?, fetched_at=? WHERE package=?",
        (match, now, package),
    )
    conn.commit()


def delete_app(conn, package):
    conn.execute("DELETE FROM apps WHERE package=?", (package,))
    conn.commit()


def refresh_contacts(conn, require_ios=False, countries=None):
    """Rebuild the `contacts` table: one row per company + support email, so a campaign doesn't mail
    the same person once per app."""
    want = {c.lower() for c in countries or []}
    groups = {}
    where = "WHERE COALESCE(ios_url,'') <> ''" if require_ios else ""
    for r in conn.execute(f"SELECT * FROM apps {where} ORDER BY app"):
        if want and (r["country"] or "").lower() not in want:
            continue
        key = ((r["support_email"] or r["developer_email"] or "").split(",")[0].strip().lower(),
               (r["company"] or "").lower())
        if key[0]:
            groups.setdefault(key, []).append(r)
    conn.execute("DELETE FROM contacts")
    for rows in groups.values():
        both = [x for x in rows if x["both_stores"] == "Yes"]
        r = both[0] if both else rows[0]  # prefer an app that is on both stores as the sample
        ios = next((x["ios_url"] for x in rows if x["ios_url"]), "")
        conn.execute(
            "INSERT INTO contacts ("
            "email, developer_email, company, website, country, apps, app_count, "
            "play_url, ios_url, both_stores, category, rating, rating_count, icon_url, last_updated"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["support_email"],
                r["developer_email"],
                r["company"],
                r["website"],
                r["country"],
                "; ".join(x["app"] for x in rows[:10]),
                len(rows),
                r["url"] or "",
                ios,
                "Yes" if both else "No",
                r["category"] or "",
                r["rating"] if r["rating"] is not None else "",
                r["rating_count"] if r["rating_count"] is not None else "",
                r["icon_url"] or "",
                r["last_updated"] or "",
            ),
        )
    conn.commit()
    return len(groups)


def _write_csv(path, header, rows):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return len(rows)


def export_csv(conn, path):
    """Optional: dump the apps table to CSV (the database is the main store)."""
    rows = conn.execute("SELECT * FROM apps ORDER BY company, app").fetchall()
    return _write_csv(path, CSV_COLUMNS, [
        [r["support_email"], r["app"], r["company"], r["website"], r["category"], r["url"], r["developer_email"],
         r["developer_address"], r["country"], r["ios_url"] or "", r["ios_match"] or "", r["both_stores"] or "No"]
        for r in rows])


def export_contacts(conn, path):
    rows = conn.execute("SELECT * FROM contacts ORDER BY company").fetchall()
    return _write_csv(path, CONTACT_COLUMNS, [
        [r["email"], r["developer_email"], r["company"], r["website"], r["country"], r["apps"], r["app_count"],
         r["play_url"], r["ios_url"], r["both_stores"]] for r in rows])


def import_sqlite(src_path, conn):
    """Copy apps and finished searches from an old SQLite file into the current database."""
    src = sqlite3.connect(src_path)
    src.row_factory = sqlite3.Row
    have = conn.columns("apps")
    n = 0
    for r in src.execute("SELECT * FROM apps"):
        row = {k: r[k] for k in r.keys() if k in have}
        if row.get("package"):
            upsert(conn, row)
            n += 1
    try:
        for r in src.execute("SELECT term, country, done_at FROM searches"):
            if r["done_at"]:
                _put_search(conn, r["term"], r["country"], r["done_at"], 0)
    except sqlite3.OperationalError:
        pass
    src.close()
    return n
