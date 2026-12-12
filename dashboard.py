"""Read-only monitoring page + paginated apps API.

    python dashboard.py                 # http://127.0.0.1:8080  (uses DATABASE_URL, else config.json's SQLite file)
    HOST=0.0.0.0 PORT=8080 DASHBOARD_PASSWORD=secret python dashboard.py

Apps API (paginated; returns full app rows including emails when authenticated):
    GET /api/apps?limit=100&offset=0
    GET /api/apps?with_email=1&limit=500
    GET /api/apps?both_stores=1&q=fitness
    Authorization: Basic … (DASHBOARD_PASSWORD)  or  Bearer <SCRAPER_API_KEY>
"""
import base64
import hmac
import json
import os
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote_plus

from scraper import db
from scraper.categories import category_terms
from scraper.run import db_target, load_config, resolve_countries

DAYS = 30
APPS_DEFAULT_LIMIT = 100
APPS_MAX_LIMIT = 500
APP_SELECT_COLS = (
    "package, app, company, website, category, url, support_email, developer_email, "
    "developer_address, country, crawl_region, fetched_at, ios_url, ios_match, both_stores, "
    "rating, rating_count, icon_url, last_updated"
)


def _n(conn, where=""):
    return conn.execute(f"SELECT COUNT(*) AS n FROM apps {where}").fetchone()["n"]


def collect_logs(conn, after=0, limit=300, issues=False):
    where = "level IN ('WARNING','ERROR','CRITICAL')" if issues else "1=1"
    if after:
        rows = conn.execute(f"SELECT id, ts, level, message FROM logs WHERE id > ? AND {where} ORDER BY id LIMIT ?", (after, limit)).fetchall()
    else:
        rows = list(reversed(conn.execute(f"SELECT id, ts, level, message FROM logs WHERE {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()))
    return [{"id": r["id"], "ts": r["ts"], "level": r["level"], "message": r["message"]} for r in rows]


def _clamp_int(value, default, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "y")


def _apps_where(with_email=False, both_stores=False, q=""):
    """Build a parameterized WHERE clause. Returns (sql_suffix, params)."""
    clauses = []
    params = []
    if with_email:
        clauses.append("COALESCE(support_email, '') <> ''")
    if both_stores:
        clauses.append("both_stores = 'Yes'")
    term = str(q or "").strip()
    if term:
        like = f"%{term}%"
        clauses.append(
            "(package LIKE ? OR COALESCE(app,'') LIKE ? OR COALESCE(company,'') LIKE ? "
            "OR COALESCE(support_email,'') LIKE ? OR COALESCE(website,'') LIKE ?)"
        )
        params.extend([like, like, like, like, like])
    if not clauses:
        return "", []
    return "WHERE " + " AND ".join(clauses), params


def _row_to_dict(row):
    if isinstance(row, dict):
        return dict(row)
    try:
        return {k: row[k] for k in row.keys()}
    except Exception:
        return dict(row)


def collect_apps(conn, *, limit=APPS_DEFAULT_LIMIT, offset=0, with_email=False, both_stores=False, q=""):
    """Paginated apps list from the scraper DB (SQLite or Postgres)."""
    safe_limit = _clamp_int(limit, APPS_DEFAULT_LIMIT, 1, APPS_MAX_LIMIT)
    safe_offset = _clamp_int(offset, 0, 0, 10_000_000)
    where_sql, where_params = _apps_where(with_email=with_email, both_stores=both_stores, q=q)

    total = int(
        conn.execute(f"SELECT COUNT(*) AS n FROM apps {where_sql}", tuple(where_params)).fetchone()["n"] or 0
    )

    available = conn.columns("apps")
    cols = [c for c in (x.strip() for x in APP_SELECT_COLS.split(",")) if c in available]
    if "package" not in cols:
        cols = ["package", *cols]
    select_list = ", ".join(cols) if cols else "package"

    order_sql = (
        "ORDER BY fetched_at DESC NULLS LAST, package"
        if getattr(conn, "pg", False)
        else "ORDER BY fetched_at DESC, package"
    )
    rows = conn.execute(
        f"SELECT {select_list} FROM apps {where_sql} {order_sql} LIMIT ? OFFSET ?",
        tuple(where_params) + (safe_limit, safe_offset),
    ).fetchall()
    apps = [_row_to_dict(r) for r in rows]
    next_offset = safe_offset + len(apps) if safe_offset + len(apps) < total else None

    return {
        "apps": apps,
        "pagination": {
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "returned": len(apps),
            "hasMore": next_offset is not None,
            "nextOffset": next_offset,
        },
        "filters": {
            "with_email": bool(with_email),
            "both_stores": bool(both_stores),
            "q": str(q or "").strip() or None,
        },
    }


def coverage(conn, cfg):
    """Configured categories/countries and how many have at least one finished search."""
    cfg = cfg or {}
    terms = list(cfg.get("search_terms") or []) + category_terms(cfg.get("categories"))
    countries = resolve_countries(cfg.get("countries"))
    done = [(r["term"], r["country"]) for r in conn.execute("SELECT term, country FROM searches WHERE done_at <> ''")]
    done_terms = {t[4:] if t.startswith("ios:") else t for t, _ in done}
    done_countries = {c for _, c in done}
    return {"categories": {"done": len(done_terms & set(terms)), "total": len(terms)},
            "countries": {"done": len(done_countries & set(countries)), "total": len(countries)}}


def collect_stats(conn, today=None, cfg=None):
    today = today or date.today()
    per_day = {r["day"]: (r["saved"], r["both"]) for r in conn.execute(
        "SELECT SUBSTR(fetched_at, 1, 10) AS day, COUNT(*) AS saved, "
        "SUM(CASE WHEN both_stores = 'Yes' THEN 1 ELSE 0 END) AS both FROM apps "
        "WHERE fetched_at IS NOT NULL AND fetched_at <> '' GROUP BY SUBSTR(fetched_at, 1, 10)")}
    days = []
    for i in range(DAYS - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        saved, both = per_day.get(d, (0, 0))
        days.append({"day": d, "saved": int(saved or 0), "both": int(both or 0)})
    last = conn.execute("SELECT MAX(fetched_at) AS t FROM apps").fetchone()["t"]
    return {
        "total": _n(conn),
        "both": _n(conn, "WHERE both_stores = 'Yes'"),
        "ios_total": _n(conn, "WHERE COALESCE(ios_url,'') <> ''"),
        "android_total": _n(conn, "WHERE COALESCE(url,'') <> ''"),
        **coverage(conn, cfg),
        "last_log": (conn.execute("SELECT ts FROM logs ORDER BY id DESC LIMIT 1").fetchone() or {"ts": None})["ts"],
        "app_store_only": _n(conn, "WHERE COALESCE(url,'') = ''"),
        "play_only": _n(conn, "WHERE COALESCE(ios_url,'') = '' AND COALESCE(url,'') <> ''"),
        "unresolved": _n(conn, "WHERE ios_match = 'ios-only'"),
        "with_email": _n(conn, "WHERE COALESCE(support_email,'') <> ''"),
        "companies": conn.execute("SELECT COUNT(*) AS n FROM contacts").fetchone()["n"],
        "searches_done": conn.execute("SELECT COUNT(*) AS n FROM searches WHERE done_at <> ''").fetchone()["n"],
        "today": days[-1]["saved"],
        "last_saved": last,
        "days": days,
        "older": sum(v[0] for k, v in per_day.items() if k < days[0]["day"]),
    }


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html"), encoding="utf-8").read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _authorised(self):
        """Basic (DASHBOARD_PASSWORD) or Bearer (SCRAPER_API_KEY / DASHBOARD_API_KEY).

        If neither password nor API key is set, allow local/dev access.
        """
        pw = os.environ.get("DASHBOARD_PASSWORD") or ""
        api_key = os.environ.get("SCRAPER_API_KEY") or os.environ.get("DASHBOARD_API_KEY") or ""
        if not pw and not api_key:
            return True

        h = self.headers.get("Authorization", "")
        if api_key and h.startswith("Bearer "):
            given = h[7:].strip()
            return hmac.compare_digest(given.encode(), api_key.encode())
        if pw and h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode().split(":", 1)[-1]
                return hmac.compare_digest(given.encode(), pw.encode())
            except Exception:
                return False
        # Allow Bearer == DASHBOARD_PASSWORD for convenience when only Basic is configured.
        if pw and h.startswith("Bearer "):
            given = h[7:].strip()
            return hmac.compare_digest(given.encode(), pw.encode())
        return False

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        if not self._authorised():
            if self.headers.get("Authorization"):
                time.sleep(1)  # slow down password guessing
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="scraper"')
            self.end_headers()
            return
        path, _, query = self.path.partition("?")
        parsed = parse_qs(query, keep_blank_values=False)
        q = {k: unquote_plus(v[0]) for k, v in parsed.items() if v}

        if path in ("/api/stats", "/api/logs", "/api/apps"):
            try:
                conn = db.connect(self.server.target)
                if path == "/api/stats":
                    data = collect_stats(conn, cfg=self.server.cfg)
                elif path == "/api/logs":
                    data = collect_logs(conn, int(q.get("after", 0) or 0), 300, q.get("issues") == "1")
                else:
                    data = collect_apps(
                        conn,
                        limit=q.get("limit", APPS_DEFAULT_LIMIT),
                        offset=q.get("offset", 0),
                        with_email=_truthy(q.get("with_email")),
                        both_stores=_truthy(q.get("both_stores")),
                        q=q.get("q", ""),
                    )
                body, code = json.dumps(data, default=str).encode(), 200
                conn.close()
            except Exception as e:  # keep the page alive if the DB is briefly unavailable
                body, code = json.dumps({"error": str(e)}).encode(), 503
            ctype = "application/json"
        elif path in ("/", "/index.html"):
            body, code, ctype = PAGE.encode(), 200, "text/html; charset=utf-8"
        else:
            body, code, ctype = b"not found", 404, "text/plain"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)


def make_server(target, host="127.0.0.1", port=8080, cfg=None):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.target, srv.cfg = target, cfg or {}
    return srv


if __name__ == "__main__":
    cfg = load_config(os.environ.get("CONFIG", "config.json"))
    target = db_target(cfg)
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8080"))
    print(f"dashboard on http://{host}:{port}" + ("  (password protected)" if os.environ.get("DASHBOARD_PASSWORD") else ""))
    make_server(target, host, port, cfg).serve_forever()
