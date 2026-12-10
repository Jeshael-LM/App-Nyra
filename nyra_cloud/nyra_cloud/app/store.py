"""Almacenamiento con un contrato único y dos implementaciones:
  · SqliteStore    → desarrollo local, pruebas, o un servidor con disco persistente.
  · FirestoreStore → Cloud Run (capa gratuita de Firestore). Sin índices compuestos; el borrado es manual (el TTL automático NO es gratis)."""
import json
import os
import sqlite3
import threading


class Store:
    def get_session(self, sid): raise NotImplementedError
    def put_session(self, sid, history, now): raise NotImplementedError
    def put_action(self, a): raise NotImplementedError
    def get_action(self, aid): raise NotImplementedError
    def update_action(self, aid, **fields): raise NotImplementedError
    def pending_actions(self): raise NotImplementedError
    def add_inbox(self, item, now): raise NotImplementedError
    def list_inbox(self, since, limit=50): raise NotImplementedError
    def cleanup(self, now): raise NotImplementedError

    _last_ts = 0

    def _ts(self, now):                       # marca de tiempo (ms) estrictamente creciente: sirve de cursor del inbox
        self._last_ts = max(int(now * 1000), self._last_ts + 1)
        return self._last_ts


SESSION_TTL, INBOX_TTL, ACTION_RETENTION = 7 * 86400, 14 * 86400, 7 * 86400


class SqliteStore(Store):
    def __init__(self, path=":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, data TEXT, updated REAL);
                CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, app TEXT, status TEXT, data TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS inbox(ts INTEGER PRIMARY KEY, data TEXT);""")

    def _q(self, sql, args=(), commit=False, one=False):
        with self._lock:
            cur = self._db.execute(sql, args)
            if commit:
                self._db.commit()
            return cur.fetchone() if one else cur.fetchall()

    def get_session(self, sid):
        r = self._q("SELECT data FROM sessions WHERE id=?", (sid,), one=True)
        return json.loads(r[0]) if r else []

    def put_session(self, sid, history, now):
        self._q("INSERT INTO sessions(id,data,updated) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated=excluded.updated",
                (sid, json.dumps(history), now), commit=True)

    def put_action(self, a):
        self._q("INSERT OR REPLACE INTO actions(id,app,status,data,created) VALUES(?,?,?,?,?)", (a["id"], a["app"], a["status"], json.dumps(a), a["created"]), commit=True)

    def get_action(self, aid):
        r = self._q("SELECT data FROM actions WHERE id=?", (aid,), one=True)
        return json.loads(r[0]) if r else None

    def update_action(self, aid, **fields):
        a = self.get_action(aid)
        if not a:
            return None
        a.update(fields)
        self.put_action(a)
        return a

    def pending_actions(self):
        return [json.loads(r[0]) for r in self._q("SELECT data FROM actions WHERE status='pending' ORDER BY created")]

    def add_inbox(self, item, now):
        ts = self._ts(now)
        item = {**item, "ts": ts, "id": f"in_{ts}"}
        self._q("INSERT INTO inbox(ts,data) VALUES(?,?)", (ts, json.dumps(item)), commit=True)
        return item

    def list_inbox(self, since, limit=50):
        return [json.loads(r[0]) for r in self._q("SELECT data FROM inbox WHERE ts>? ORDER BY ts LIMIT ?", (since, limit))]

    def cleanup(self, now):
        n1 = len(self._q("SELECT 1 FROM sessions WHERE updated<?", (now - SESSION_TTL,)))
        self._q("DELETE FROM sessions WHERE updated<?", (now - SESSION_TTL,), commit=True)
        n2 = len(self._q("SELECT 1 FROM inbox WHERE ts<?", (int((now - INBOX_TTL) * 1000),)))
        self._q("DELETE FROM inbox WHERE ts<?", (int((now - INBOX_TTL) * 1000),), commit=True)
        dead = [r[0] for r in self._q("SELECT id, data FROM actions WHERE created<?", (now - ACTION_RETENTION,)) if _stale_action(json.loads(r[1]), now)]
        for aid in dead:
            self._q("DELETE FROM actions WHERE id=?", (aid,), commit=True)
        return {"sessions": n1, "inbox": n2, "actions": len(dead)}


def _stale_action(a, now):
    """Acciones viejas que ya no sirven: las terminadas, y las pendientes que expiraron sin que nadie las decidiera. Una pendiente VIGENTE nunca se borra."""
    return a.get("status") != "pending" or a.get("expires_at", 0) < now


def _where(q, field, op, value):
    """Firestore ≥ 2.x prefiere FieldFilter; si no existe (o en el simulador de pruebas) se usa la forma posicional."""
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return q.where(filter=FieldFilter(field, op, value))
    except Exception:
        return q.where(field, op, value)


class FirestoreStore(Store):
    def __init__(self, client=None, prefix="nyra_"):
        if client is None:
            from google.cloud import firestore          # en Cloud Run toma el proyecto y las credenciales del servicio
            client = firestore.Client()
        self.db, self.p = client, prefix

    def _c(self, name):
        return self.db.collection(self.p + name)

    def get_session(self, sid):
        d = self._c("sessions").document(sid).get()
        return (d.to_dict() or {}).get("history", []) if d.exists else []

    def put_session(self, sid, history, now):
        self._c("sessions").document(sid).set({"history": history, "updated": now})

    def put_action(self, a):
        self._c("actions").document(a["id"]).set(a)

    def get_action(self, aid):
        d = self._c("actions").document(aid).get()
        return d.to_dict() if d.exists else None

    def update_action(self, aid, **fields):
        ref = self._c("actions").document(aid)
        d = ref.get()
        if not d.exists:
            return None
        ref.update(fields)
        return {**d.to_dict(), **fields}

    def pending_actions(self):
        docs = [d.to_dict() for d in _where(self._c("actions"), "status", "==", "pending").stream()]
        return sorted(docs, key=lambda a: a["created"])

    def add_inbox(self, item, now):
        ts = self._ts(now)
        item = {**item, "ts": ts, "id": f"in_{ts}_{os.urandom(2).hex()}"}
        self._c("inbox").document(item["id"]).set(item)
        return item

    def list_inbox(self, since, limit=50):
        q = _where(self._c("inbox"), "ts", ">", since).order_by("ts").limit(limit)
        return [d.to_dict() for d in q.stream()]

    def cleanup(self, now):
        out = {}
        for name, field, cut in (("sessions", "updated", now - SESSION_TTL), ("inbox", "ts", int((now - INBOX_TTL) * 1000))):
            n = 0
            for d in _where(self._c(name), field, "<", cut).limit(200).stream():
                d.reference.delete()
                n += 1
            out[name] = n
        n = 0
        for d in _where(self._c("actions"), "created", "<", now - ACTION_RETENTION).limit(200).stream():
            if _stale_action(d.to_dict(), now):
                d.reference.delete()
                n += 1
        out["actions"] = n
        return out
