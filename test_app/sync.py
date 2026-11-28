"""Синхронізація між офісами (17.23): кожен офіс має свій сервер, сервери обмінюються змінами і показують чужі години
read-only. Див. docs/17-sync.md.

Своє не змінюється: тригери пишуть у sync_log, що змінилось; чужі записи лежать в окремій таблиці foreign_records
(origin + uid), тож чужий сервер не може переписати місцеві дані. Ідентифікатор запису — «server_id:таблиця:id».
Автентифікація — HMAC-SHA256 за спільним секретом; зовнішні адреси лише https (приватні/локальні мережі — і http).
"""
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.request
from urllib.parse import urlsplit, quote

log = logging.getLogger("crewhub.sync")

TABLES = ("users", "shifts", "breaks", "adjustments", "requests", "schedule")
# Колонки, зміна яких потрапляє в журнал (без last_seen/батареї: пінг щохвилини не має роздувати журнал)
WATCH = {
    "users": "full_name, job_title, department, location_id, status, role",
    "shifts": "user_id, location_id, started_at, ended_at, status, close_reason, hourly_rate, is_edited, note",
    "breaks": "shift_id, kind, is_paid, started_at, ended_at, rate_pct",
    "adjustments": "user_id, amount, reason, day, created_at",
    "requests": "user_id, type, status, starts_on, ends_on, comment, created_at",
    "schedule": "user_id, location_id, starts_at, ends_at, note",
}
SKEW = 300            # с: допустимий розбіг годинників у підписі
MAX_BODY = 4_000_000
BATCH = 300           # записів за один обмін
LOG_KEEP_DAYS = 60
DEFAULT_EVERY = 5     # хв

SQL = """
create table if not exists sync_log (seq integer primary key autoincrement, tbl text not null, rid integer not null,
  op text not null, ts integer not null);
create index if not exists sync_log_rec on sync_log(tbl, rid);
create table if not exists foreign_records (uid text primary key, origin text not null, office text, tbl text not null,
  rid integer not null, updated_at integer not null, deleted integer not null default 0, data text not null);
create index if not exists foreign_records_o on foreign_records(origin, tbl);
"""


def peer_key(url):
    return hashlib.sha1(url.encode()).hexdigest()[:10]


def url_allowed(url):
    """https — завжди; http — лише для localhost і приватних адрес (довірена мережа)."""
    p = urlsplit(url or "")
    if p.scheme == "https" and p.hostname:
        return True
    if p.scheme == "http" and p.hostname:
        if p.hostname == "localhost":
            return True
        try:
            a = ipaddress.ip_address(p.hostname)
            return a.is_private or a.is_loopback
        except ValueError:
            return False
    return False


def sign(secret, ts, method, target, body):
    msg = f"{ts}\n{method.upper()}\n{target}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def http_call(method, url, headers, body, timeout=20):
    """Окрема функція, щоб тести підміняли мережу. Повертає (код, текст)."""
    req = urllib.request.Request(url, data=body if method == "POST" else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — адреси перевіряє url_allowed
            return r.status, r.read(MAX_BODY).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000).decode("utf-8", "replace")


class Sync:
    def __init__(self, core):
        self.core = core
        self.state = {}        # {url: {ok_at, error, pushed, pulled, queued}}
        self.last_run = 0.0
        self.fails = {}        # {ip: [час, ...]} невдалі підписи — проти перебору секрету
        self.http = None       # підміна транспорту в тестах: функція як http_call

    # ---------- налаштування ----------
    def conf(self, conn):
        m = self.core.meta_get
        try:
            peers = json.loads(m(conn, "sync_peers") or "[]")
        except ValueError:
            peers = []
        try:
            every = max(1, int(m(conn, "sync_every") or DEFAULT_EVERY))
        except ValueError:
            every = DEFAULT_EVERY
        return {"secret": m(conn, "sync_secret") or "", "peers": [p for p in peers if isinstance(p, str)],
                "every": every, "office": m(conn, "sync_office") or ""}

    def office_name(self, conn):
        return self.conf(conn)["office"] or self.core.setting("company_name", conn) or "Офіс"

    def enabled(self, conn):
        c = self.conf(conn)
        return len(c["secret"]) >= 12

    def save_conf(self, conn, secret=None, peers=None, every=None, office=None):
        ms = self.core.meta_set
        if secret:
            ms(conn, "sync_secret", secret)
        if peers is not None:
            clean = []
            for p in peers:
                p = (p or "").strip().rstrip("/")
                if p and url_allowed(p) and p not in clean:
                    clean.append(p)
            ms(conn, "sync_peers", json.dumps(clean))
        if every is not None:
            ms(conn, "sync_every", max(1, min(int(every), 1440)))
        if office is not None:
            ms(conn, "sync_office", office.strip()[:60])

    # ---------- схема ----------
    def setup(self, conn):
        conn.executescript(SQL)
        for t, cols in WATCH.items():
            conn.execute(f"drop trigger if exists sync_{t}_i")
            conn.execute(f"drop trigger if exists sync_{t}_u")
            conn.execute(f"drop trigger if exists sync_{t}_d")
            conn.execute(f"create trigger sync_{t}_i after insert on {t} begin insert into sync_log(tbl, rid, op, ts)"
                         f" values ('{t}', new.id, 'u', cast(strftime('%s','now') as integer)); end")
            conn.execute(f"create trigger sync_{t}_u after update of {cols} on {t} begin insert into sync_log(tbl, rid, op, ts)"
                         f" values ('{t}', new.id, 'u', cast(strftime('%s','now') as integer)); end")
            conn.execute(f"create trigger sync_{t}_d after delete on {t} begin insert into sync_log(tbl, rid, op, ts)"
                         f" values ('{t}', old.id, 'd', cast(strftime('%s','now') as integer)); end")
        if not self.core.meta_get(conn, "sync_seeded"):  # перший запуск: усе наявне йде в журнал, щоб інші офіси його побачили
            for t in TABLES:
                conn.execute(f"insert into sync_log(tbl, rid, op, ts) select '{t}', id, 'u', cast(strftime('%s','now') as integer) from {t}")
            self.core.meta_set(conn, "sync_seeded", 1)

    # ---------- серіалізація ----------
    def _names(self, conn):
        users = {r["id"]: r["full_name"] for r in conn.execute("select id, full_name from users")}
        locs = {r["id"]: r["name"] for r in conn.execute("select id, name from locations")}
        return users, locs

    def serialize(self, conn, tbl, rid, names=None, rules=None):
        row = conn.execute(f"select * from {tbl} where id = ?", (rid,)).fetchone()
        if not row:
            return None
        users, locs = names or self._names(conn)
        r = dict(row)
        if tbl == "users":
            return {"full_name": r["full_name"], "job_title": r["job_title"], "department": r["department"],
                    "location": locs.get(r["location_id"]), "status": r["status"], "role": r["role"]}
        if tbl == "shifts":
            st = self.core.shift_stats(conn, row, rules=rules)
            return {"user_id": r["user_id"], "user": users.get(r["user_id"]), "location": locs.get(r["location_id"]),
                    "started_at": r["started_at"], "ended_at": r["ended_at"], "status": r["status"], "edited": r["is_edited"],
                    "worked_seconds": int(st["worked_seconds"]), "earnings": round(st["earnings"], 2)}
        if tbl == "breaks":
            return {k: r[k] for k in ("shift_id", "kind", "is_paid", "started_at", "ended_at")}
        if tbl == "adjustments":
            return {"user_id": r["user_id"], "user": users.get(r["user_id"]), "amount": r["amount"], "reason": r["reason"], "day": r["day"]}
        if tbl == "requests":
            return {"user_id": r["user_id"], "user": users.get(r["user_id"]), "type": r["type"], "status": r["status"],
                    "starts_on": r["starts_on"], "ends_on": r["ends_on"]}
        if tbl == "schedule":
            return {"user_id": r["user_id"], "user": users.get(r["user_id"]), "location": locs.get(r["location_id"]),
                    "starts_at": r["starts_at"], "ends_at": r["ends_at"], "note": r["note"]}

    def changes_since(self, conn, since, limit=BATCH):
        """(записи, курсор, є_ще): останній стан кожного змінненого запису з журналу після since."""
        sid = self.core.meta_get(conn, "server_id")
        office = self.office_name(conn)
        rows = conn.execute("select tbl, rid, max(seq) as seq, max(ts) as ts from sync_log where seq > ? group by tbl, rid"
                            " order by seq limit ?", (since, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        names, rules = self._names(conn), self.core.pay_rules(conn)
        out = []
        for r in rows:
            data = self.serialize(conn, r["tbl"], r["rid"], names, rules)
            out.append({"uid": f"{sid}:{r['tbl']}:{r['rid']}", "origin": sid, "office": office, "tbl": r["tbl"], "rid": r["rid"],
                        "updated_at": r["ts"], "deleted": data is None, "data": data or {}})
        cursor = rows[-1]["seq"] if rows else since
        return out, cursor, more

    def queued(self, conn, push_cursor):
        return conn.execute("select count(*) from (select 1 from sync_log where seq > ? group by tbl, rid)", (push_cursor,)).fetchone()[0]

    # ---------- прийом ----------
    def apply(self, conn, sender, records):
        """Зберігає чужі записи. Свої/чужі від імені іншого сервера відхиляє. Новіший updated_at виграє. Повертає (прийнято, пропущено)."""
        own = self.core.meta_get(conn, "server_id")
        ok = skipped = 0
        for rec in records[:BATCH * 2]:
            try:
                origin, tbl, rid = rec["origin"], rec["tbl"], int(rec["rid"])
                ts = int(rec["updated_at"])
                if (origin != sender or origin == own or tbl not in TABLES or not re.fullmatch(r"[0-9a-f]{16}", origin)
                        or rec["uid"] != f"{origin}:{tbl}:{rid}"):
                    skipped += 1
                    continue
                data = json.dumps(rec.get("data") or {}, ensure_ascii=False)
                if len(data) > 20000:
                    skipped += 1
                    continue
                old = conn.execute("select updated_at from foreign_records where uid = ?", (rec["uid"],)).fetchone()
                if old and old["updated_at"] > ts:
                    skipped += 1
                    continue
                conn.execute("insert into foreign_records(uid, origin, office, tbl, rid, updated_at, deleted, data) values (?,?,?,?,?,?,?,?)"
                             " on conflict(uid) do update set office=excluded.office, updated_at=excluded.updated_at,"
                             " deleted=excluded.deleted, data=excluded.data",
                             (rec["uid"], origin, str(rec.get("office") or "")[:60], tbl, rid, ts, 1 if rec.get("deleted") else 0, data))
                ok += 1
            except (KeyError, TypeError, ValueError):
                skipped += 1
        return ok, skipped

    def verify(self, conn, method, target, body, headers, ip):
        """None — підпис вірний; інакше (код, текст)."""
        t = time.time()
        recent = [x for x in self.fails.get(ip, []) if t - x < 60]
        if len(recent) >= 20:
            return 429, "Забагато спроб"
        secret = self.conf(conn)["secret"]
        sid = headers.get("X-Sync-Id", "")
        ts = headers.get("X-Sync-Ts", "")
        sig = headers.get("X-Sync-Sig", "")
        good = (len(secret) >= 12 and re.fullmatch(r"[0-9a-f]{16}", sid) and ts.isdigit() and abs(t - int(ts)) <= SKEW
                and hmac.compare_digest(sig, sign(secret, ts, method, target, body)))
        if not good:
            self.fails[ip] = recent + [t]
            return 401, "Підпис невірний"
        return None

    # ---------- клієнт ----------
    def _call(self, conn, method, url, path, body=b""):
        c = self.conf(conn)
        ts = str(int(time.time()))
        headers = {"X-Sync-Id": self.core.meta_get(conn, "server_id"), "X-Sync-Ts": ts,
                   "X-Sync-Sig": sign(c["secret"], ts, method, path, body), "Content-Type": "application/json"}
        code, text = (self.http or http_call)(method, url + path, headers, body)
        if code != 200:
            raise RuntimeError(f"HTTP {code}")
        return json.loads(text)

    def sync_peer(self, url):
        core = self.core
        st = self.state.setdefault(url, {"ok_at": 0, "error": None, "pushed": 0, "pulled": 0, "queued": 0})
        try:
            if not url_allowed(url):
                raise RuntimeError("адреса не https")
            k = peer_key(url)
            for _ in range(20):  # надсилаємо порціями, поки є що
                conn = core.connect()
                try:
                    cur = int(core.meta_get(conn, f"sync_push_{k}") or 0)
                    recs, cursor, more = self.changes_since(conn, cur)
                    if recs:
                        res = self._call(conn, "POST", url, "/sync/push", json.dumps({"records": recs}).encode())
                        if not res.get("ok"):
                            raise RuntimeError(res.get("error") or "відмова")
                        st["pushed"] += len(recs)
                    with core._lock:
                        core.meta_set(conn, f"sync_push_{k}", cursor)
                        conn.commit()
                    st["queued"] = self.queued(conn, cursor)
                finally:
                    conn.close()
                if not more:
                    break
            for _ in range(20):
                conn = core.connect()
                try:
                    cur = int(core.meta_get(conn, f"sync_pull_{k}") or 0)
                    res = self._call(conn, "GET", url, f"/sync/pull?since={cur}")
                    sender = res.get("server_id")
                    with core._lock:
                        ok, _sk = self.apply(conn, sender, res.get("records") or [])
                        core.meta_set(conn, f"sync_pull_{k}", int(res.get("cursor", cur)))
                        core.meta_set(conn, f"sync_peer_{k}", sender or "")
                        conn.commit()
                    st["pulled"] += ok
                finally:
                    conn.close()
                if not res.get("more"):
                    break
            st.update(ok_at=int(time.time()), error=None)
        except Exception as e:  # noqa: BLE001 — зв'язку немає: зміни лишаються в черзі (журнал + курсор), наступна спроба сама
            st["error"] = f"{type(e).__name__}: {e}"[:200]
            log.warning("Синхронізація з %s: %s", url, st["error"])

    def step(self, force=False):
        conn = self.core.connect()
        try:
            c = self.conf(conn)
            if not self.enabled(conn) or not c["peers"]:
                return
            if not force and time.time() - self.last_run < c["every"] * 60:
                return
            self.last_run = time.time()
            with self.core._lock:
                conn.execute("delete from sync_log where ts < ? and seq < (select coalesce(max(seq), 0) from sync_log)",
                             (int(time.time()) - LOG_KEEP_DAYS * 86400,))
                conn.commit()
        finally:
            conn.close()
        for url in c["peers"]:
            self.sync_peer(url)

    def status(self, conn):
        c = self.conf(conn)
        peers = []
        for url in c["peers"]:
            s = self.state.get(url, {})
            cur = int(self.core.meta_get(conn, f"sync_push_{peer_key(url)}") or 0)
            peers.append({"url": url, "ok_at": s.get("ok_at", 0), "error": s.get("error"), "pushed": s.get("pushed", 0),
                          "pulled": s.get("pulled", 0), "queued": self.queued(conn, cur)})
        return {"enabled": self.enabled(conn) and bool(c["peers"]), "peers": peers}

    # ---------- чужі дані для адмінки ----------
    def foreign(self, conn, tbl, office=None):
        q, a = "select * from foreign_records where tbl = ? and deleted = 0", [tbl]
        if office:
            q += " and origin = ?"
            a.append(office)
        out = []
        for r in conn.execute(q, a):
            d = json.loads(r["data"])
            d.update(origin=r["origin"], office=r["office"], rid=r["rid"], updated_at=r["updated_at"])
            out.append(d)
        return out

    def offices(self, conn):
        return [dict(r) for r in conn.execute("select origin, office, count(*) as n from foreign_records group by origin order by office")]

    def people(self, conn, office=None):
        return sorted(self.foreign(conn, "users", office), key=lambda d: (d["office"] or "", d["full_name"] or ""))

    def monthly(self, conn, office=None):
        """{(місяць, origin, office, точка): {hours, pay, bonuses, penalties, total, shifts}} з чужих змін і бонусів/штрафів."""
        acc = {}

        def slot(month, d, loc):
            return acc.setdefault((month, d["origin"], d["office"], loc or "Без точки"),
                                  {"shifts": 0, "hours": 0.0, "pay": 0.0, "bonuses": 0.0, "penalties": 0.0, "dayoffs": 0})
        for d in self.foreign(conn, "shifts", office):
            if d.get("ended_at"):
                s = slot(time.strftime("%Y-%m", time.localtime(d["started_at"])), d, d.get("location"))
                s["shifts"] += 1
                s["hours"] += d["worked_seconds"] / 3600
                s["pay"] += d["earnings"]
        for d in self.foreign(conn, "adjustments", office):
            loc = self._user_loc(conn, d["origin"], d["user_id"])
            s = slot((d.get("day") or "")[:7], d, loc)
            s["bonuses" if d["amount"] > 0 else "penalties"] += d["amount"]
        for d in self.foreign(conn, "requests", office):
            if d["type"] == "day_off" and d["status"] == "approved" and d.get("starts_on"):
                slot(d["starts_on"][:7], d, self._user_loc(conn, d["origin"], d["user_id"]))["dayoffs"] += 1
        out = []
        for (m, origin, off, loc), v in sorted(acc.items(), key=lambda kv: (kv[0][0], kv[0][2] or ""), reverse=True):
            v = {k: round(x, 2) for k, x in v.items()}
            v["total"] = round(v["pay"] + v["bonuses"] + v["penalties"], 2)
            out.append({"month": m, "origin": origin, "office": off, "loc": loc, **v})
        return out

    def _user_loc(self, conn, origin, uid):
        r = conn.execute("select data from foreign_records where uid = ? and deleted = 0", (f"{origin}:users:{uid}",)).fetchone()
        return json.loads(r["data"]).get("location") if r else None

    def payroll(self, conn, month, office=None):
        """Хто з чужих офісів скільки відпрацював у місяці (YYYY-MM): список по людях."""
        acc = {}
        for d in self.foreign(conn, "shifts", office):
            if d.get("ended_at") and time.strftime("%Y-%m", time.localtime(d["started_at"])) == month:
                a = acc.setdefault((d["origin"], d["user_id"]), {"office": d["office"], "user": d.get("user") or "?", "shifts": 0, "hours": 0.0,
                                                                  "pay": 0.0, "bonuses": 0.0, "penalties": 0.0})
                a["shifts"] += 1
                a["hours"] += d["worked_seconds"] / 3600
                a["pay"] += d["earnings"]
        for d in self.foreign(conn, "adjustments", office):
            if (d.get("day") or "")[:7] == month:
                a = acc.setdefault((d["origin"], d["user_id"]), {"office": d["office"], "user": d.get("user") or "?", "shifts": 0, "hours": 0.0,
                                                                  "pay": 0.0, "bonuses": 0.0, "penalties": 0.0})
                a["bonuses" if d["amount"] > 0 else "penalties"] += d["amount"]
        out = []
        for a in sorted(acc.values(), key=lambda x: (x["office"] or "", x["user"])):
            a = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in a.items()}
            a["total"] = round(a["pay"] + a["bonuses"] + a["penalties"], 2)
            out.append(a)
        return out

    def schedule(self, conn, office=None):
        return sorted(self.foreign(conn, "schedule", office), key=lambda d: d["starts_at"])


def target_of(request):
    """Те, що підписується: шлях разом із рядком запиту."""
    return request.path + ("?" + request.query_string.decode() if request.query_string else "")


__all__ = ["Sync", "sign", "url_allowed", "quote"]
