import asyncio
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import types

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "client")]
import nyra_client as nc                                    # noqa: E402
from app import outbound                                    # noqa: E402
from app.brain import parse_reply                           # noqa: E402
from app.config import Settings                             # noqa: E402
from app.main import create_app                             # noqa: E402
from app.store import FirestoreStore, SqliteStore           # noqa: E402

SECRET, SECRET2 = "s" * 40, "t" * 40
USER_TOKEN = "tok-usuario-" + "x" * 30
ACTIONS = {"luz.encender": {"risk": "low", "desc": "Enciende una luz"}, "luz.apagar": {"risk": "low", "desc": "Apaga una luz"},
           "puerta.abrir": {"risk": "high", "desc": "Abre la puerta"}}
WEBHOOK = "https://app.test/nyra/webhook?v=1"


def make_settings(**over):
    apps = {"mi_app": {"secret": SECRET, "webhook_url": WEBHOOK, "scopes": ["chat", "events", "actions"], "auto_low": False, "actions": ACTIONS},
            "auto_app": {"secret": SECRET2, "webhook_url": "https://auto.test/hook", "scopes": ["chat", "events", "actions"], "auto_low": True, "actions": ACTIONS},
            "solo_eventos": {"secret": "e" * 40, "scopes": ["events"]}}
    kw = {"rate_per_min": 10000, **over}
    return Settings(apps=apps, user_token_sha256=hashlib.sha256(USER_TOKEN.encode()).hexdigest(), **kw)


class Clock:
    def __init__(self, t): self.t = t
    def __call__(self): return self.t


def make_env(store=None, settings=None, brain=None):
    clock, hooks, plan = Clock(1_800_000_000.0), [], []
    def handler(req):
        hooks.append(req)
        code, js = plan.pop(0) if plan else (200, {})
        return httpx.Response(code, json=js)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    st = store or SqliteStore()
    app = create_app(settings or make_settings(), store=st, brain=brain, http=http, clock=clock)
    return types.SimpleNamespace(app=app, c=TestClient(app), clock=clock, hooks=hooks, plan=plan, store=st)


def call(env, method, path, payload=None, *, app="mi_app", secret=SECRET, ts=None, nonce=None, user=False, raw=None, sign_path=None):
    body = raw if raw is not None else (json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b"")
    headers = {}
    if user:
        headers["authorization"] = "Bearer " + USER_TOKEN
    else:
        ts = str(int(env.clock())) if ts is None else str(ts)
        nonce = nonce or os.urandom(12).hex()
        headers.update({"x-nyra-app": app, "x-nyra-timestamp": ts, "x-nyra-nonce": nonce, "x-nyra-signature": nc.sign(secret, ts, nonce, method, sign_path or path, body)})
    if body:
        headers["content-type"] = "application/json"
    return env.c.request(method, path, content=body or None, headers=headers)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def fast(_): return None
    monkeypatch.setattr(outbound.asyncio, "sleep", fast)


# ───────────── autenticación entre nubes ─────────────
def test_healthz_y_docs_cerradas():
    e = make_env()
    assert e.c.get("/healthz").json()["ok"] is True
    assert e.c.get("/docs").status_code == 404 and e.c.get("/openapi.json").status_code == 404


def test_firma_valida_y_rechazos():
    e = make_env()
    assert call(e, "POST", "/v1/chat", {"message": "hola"}).status_code == 200
    assert call(e, "POST", "/v1/chat", {"message": "hola"}, secret="x" * 40).status_code == 401             # firma con otro secreto
    assert call(e, "POST", "/v1/chat", {"message": "hola"}, app="no_existe").status_code == 401             # app desconocida
    r = e.c.post("/v1/chat", json={"message": "hola"}); assert r.status_code == 401                          # sin firma


def test_cuerpo_alterado_y_query_alterada():
    e = make_env()
    body = json.dumps({"message": "hola"}, separators=(",", ":")).encode()
    ts, nonce = str(int(e.clock())), "n" * 16
    sig = nc.sign(SECRET, ts, nonce, "POST", "/v1/chat", body)
    hdr = {"x-nyra-app": "mi_app", "x-nyra-timestamp": ts, "x-nyra-nonce": nonce, "x-nyra-signature": sig, "content-type": "application/json"}
    assert e.c.post("/v1/chat", content=body.replace(b"hola", b"HOLA"), headers=hdr).status_code == 401      # cuerpo cambiado en tránsito
    assert call(e, "GET", "/v1/actions/act_x?z=1", sign_path="/v1/actions/act_x?z=2").status_code == 401    # query cambiada


def test_anti_repeticion_y_ventana_de_tiempo():
    e = make_env()
    assert call(e, "POST", "/v1/events", {"type": "t"}, nonce="rep" * 6).status_code == 202
    assert call(e, "POST", "/v1/events", {"type": "t"}, nonce="rep" * 6).status_code == 401                  # mismo nonce = repetición
    old = call(e, "POST", "/v1/events", {"type": "t"}, ts=int(e.clock()) - 1000); assert old.status_code == 401 and "ventana" in old.json()["error"]
    assert call(e, "POST", "/v1/events", {"type": "t"}, ts=int(e.clock()) + 1000).status_code == 401
    assert call(e, "POST", "/v1/events", {"type": "t"}, ts=int(e.clock()) - 200).status_code == 202          # dentro de la tolerancia


def test_scopes_limite_y_tamano():
    e = make_env()
    assert call(e, "POST", "/v1/chat", {"message": "hola"}, app="solo_eventos", secret="e" * 40).status_code == 403
    assert call(e, "POST", "/v1/events", {"type": "t"}, app="solo_eventos", secret="e" * 40).status_code == 202
    e2 = make_env(settings=make_settings(rate_per_min=3))
    codes = [call(e2, "POST", "/v1/events", {"type": "t"}).status_code for _ in range(5)]; assert codes == [202, 202, 202, 429, 429]
    e3 = make_env(settings=make_settings(max_body=100)); assert call(e3, "POST", "/v1/chat", {"message": "x" * 500}).status_code == 413
    assert call(make_env(), "POST", "/v1/chat", {"message": ""}).status_code == 422                          # validación de entrada


# ───────────── permisos y acciones ─────────────
def chat(e, text, **kw):
    r = call(e, "POST", "/v1/chat", {"message": text, "session_id": "cuarto"}, **kw); assert r.status_code == 200, r.text; return r.json()


def test_accion_pendiente_hasta_que_el_usuario_aprueba():
    e = make_env()
    j = chat(e, "quiero encender la luz"); a = j["action"]
    assert j["reply"]["emo"] == "happy" and a["name"] == "luz.encender" and a["status"] == "pending" and e.hooks == []   # NADA se envía aún
    inbox = call(e, "GET", "/v1/inbox", user=True).json()
    assert [p["id"] for p in inbox["pending_actions"]] == [a["id"]] and any(i["kind"] == "approval" for i in inbox["items"])
    r = call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=True).json()
    assert r["status"] == "delivered" and len(e.hooks) == 1
    hook = e.hooks[0]                                                    # el webhook llega FIRMADO y verificable con el cliente de tu app
    got = nc.verify_webhook(SECRET, dict(hook.headers), "POST", "/nyra/webhook?v=1", hook.content, seen=set(), now=e.clock())
    assert got["name"] == "luz.encender" and got["action_id"] == a["id"] and hook.headers["x-nyra-action-id"] == a["id"]
    assert call(e, "GET", "/v1/inbox", user=True).json()["pending_actions"] == []


def test_una_app_no_puede_aprobar_lo_suyo():
    e = make_env(); a = chat(e, "encender la luz")["action"]
    assert call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}).status_code == 401           # firmado como app: no sirve
    assert call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=False, app="auto_app", secret=SECRET2).status_code == 401
    r = e.c.post(f"/v1/actions/{a['id']}/decision", json={"approve": True}, headers={"authorization": "Bearer token-falso"}); assert r.status_code == 401
    assert e.hooks == [] and call(e, "GET", f"/v1/actions/{a['id']}").json()["status"] == "pending"


def test_denegar_y_no_se_puede_volver_a_decidir():
    e = make_env(); a = chat(e, "apagar la luz")["action"]
    assert call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": False}, user=True).json()["status"] == "denied"
    r = call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=True); assert r.status_code == 409 and e.hooks == []


def test_expira_sin_aprobacion():
    e = make_env(); a = chat(e, "encender la luz")["action"]
    e.clock.t += 601
    assert call(e, "GET", "/v1/inbox", user=True).json()["pending_actions"] == []
    r = call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=True); assert r.status_code == 409 and "expir" in r.json()["error"] and e.hooks == []


def test_auto_low_solo_para_riesgo_bajo():
    e = make_env()
    a = chat(e, "encender la luz", app="auto_app", secret=SECRET2)["action"]
    assert a["status"] == "delivered" and len(e.hooks) == 1                                                 # riesgo bajo + política de la app
    b = chat(e, "quiero abrir la puerta", app="auto_app", secret=SECRET2)["action"]
    assert b["name"] == "puerta.abrir" and b["status"] == "pending" and len(e.hooks) == 1                    # riesgo alto: SIEMPRE pide aprobación


def test_chat_sin_acciones_y_chat_de_usuario():
    e = make_env(); assert chat(e, "¿cómo estás?")["action"] is None
    j = call(e, "POST", "/v1/chat", {"message": "encender la luz", "app": "mi_app"}, user=True).json(); assert j["action"]["status"] == "pending"
    assert call(e, "POST", "/v1/chat", {"message": "encender la luz"}, user=True).json()["action"] is None  # sin app destino no hay acciones
    assert e.c.post("/v1/chat", json={"message": "x"}, headers={"authorization": "Bearer mal"}).status_code == 401


def test_resultado_asincrono_solo_del_dueno():
    e = make_env(); a = chat(e, "encender la luz")["action"]
    call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=True)
    assert call(e, "POST", f"/v1/actions/{a['id']}/result", {"ok": True}, app="auto_app", secret=SECRET2).status_code == 404   # otra app: ni se entera de que existe
    r = call(e, "POST", f"/v1/actions/{a['id']}/result", {"ok": True, "result": {"luz": "on"}}); assert r.json()["status"] == "done"
    assert call(e, "GET", f"/v1/actions/{a['id']}", app="auto_app", secret=SECRET2).status_code == 404
    assert call(e, "GET", f"/v1/actions/{a['id']}", user=True).json()["status"] == "done"


def test_eventos_llegan_al_inbox_con_cursor():
    e = make_env()
    assert call(e, "POST", "/v1/events", {"type": "puerta.abierta", "data": {"zona": "entrada"}, "importance": "high"}).status_code == 202
    j = call(e, "GET", "/v1/inbox", user=True).json(); it = j["items"][0]
    assert it["kind"] == "event" and it["text"] == "puerta.abierta" and it["data"]["data"]["zona"] == "entrada"
    assert call(e, "GET", f"/v1/inbox?since={j['cursor']}", user=True).json()["items"] == []
    assert call(e, "GET", "/v1/inbox").status_code == 401                                                   # el inbox es del usuario, no de las apps


def test_historial_de_sesion_persiste_y_se_acota():
    e = make_env()
    for i in range(12): chat(e, f"mensaje {i}")
    h = e.store.get_session("mi_app:cuarto")
    assert len(h) == 16 and h[-2]["t"] == "mensaje 11" and h[0]["t"] == "mensaje 4"            # 24 intercambios guardados → solo los 16 últimos
    assert e.store.get_session("mi_app:otra") == []                                             # cada sesión es independiente


# ───────────── cerebro: la salida del modelo NO es de fiar ─────────────
def test_parse_reply_valida_todo():
    acts = ACTIONS
    ok = parse_reply('{"say":"Listo","emo":"happy","ges":"nod","action":{"name":"luz.encender","params":{"cuarto":"sala"}}}', acts)
    assert ok["action"] == {"name": "luz.encender", "params": {"cuarto": "sala"}} and ok["emo"] == "happy"
    assert parse_reply('{"say":"x","action":{"name":"puerta.destruir","params":{}}}', acts)["action"] is None          # acción inventada
    assert parse_reply('{"say":"x","emo":"furioso","ges":"bailar"}', acts)["emo"] == "neutral"
    assert parse_reply('{"say":"x","ges":"bailar"}', acts)["ges"] is None
    assert parse_reply('```json\n{"say":"envuelto"}\n```', acts)["say"] == "envuelto"
    assert parse_reply("texto libre sin json", acts)["say"] == "texto libre sin json"
    assert parse_reply('{"say":"x","action":{"name":"luz.apagar","params":{"k":"%s"}}}' % ("a" * 3000), acts)["action"] is None   # parámetros enormes
    assert parse_reply('{"say":"x","action":{"name":"luz.apagar","params":"cadena"}}', acts)["action"] is None
    assert parse_reply("", acts)["say"] == "…" and len(parse_reply('{"say":"%s"}' % ("z" * 2000), acts)["say"]) == 600
    assert parse_reply('{"say":"x","action":{"name":"luz.apagar"}}', {})["action"] is None                              # app sin acciones


# ───────────── entrega de webhooks ─────────────
def run(coro): return asyncio.run(coro)


def deliver(plan, cfg=None, retries=3):
    calls = []
    def handler(req):
        calls.append(req); code, js = plan[min(len(calls) - 1, len(plan) - 1)]
        return httpx.Response(code, json=js) if isinstance(code, int) else (_ for _ in ()).throw(httpx.ConnectError("x"))
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as h:
            return await outbound.deliver(h, "mi_app", cfg or {"secret": SECRET, "webhook_url": WEBHOOK}, {"id": "act_1", "name": "luz.encender", "params": {}, "created": 1.0}, retries=retries)
    return run(go()), calls


def test_webhook_reintenta_5xx_y_429_pero_no_4xx():
    (st, d), calls = deliver([(500, {}), (429, {}), (200, {})]); assert st == "delivered" and len(calls) == 3
    (st, d), calls = deliver([(400, {})]); assert st == "failed" and len(calls) == 1 and d["http"] == 400          # error de la app: no se reintenta
    (st, d), calls = deliver([(503, {})]); assert st == "failed" and len(calls) == 3                               # agota reintentos
    (st, d), calls = deliver([("red", {}), (200, {"done": True})]); assert st == "done" and len(calls) == 2         # error de red y luego éxito
    (st, d), calls = deliver([(200, {})], cfg={"secret": SECRET}); assert st == "failed" and calls == []           # app sin webhook_url


def test_cada_reintento_lleva_nonce_nuevo_y_firma_valida():
    _, calls = deliver([(500, {}), (500, {}), (200, {})])
    nonces = [c.headers["x-nyra-nonce"] for c in calls]; assert len(set(nonces)) == 3
    seen = set()
    for c in calls: assert nc.verify_webhook(SECRET, dict(c.headers), "POST", "/nyra/webhook?v=1", c.content, seen=seen, now=1_800_000_000.0 + 0, skew=10 ** 12)["action_id"] == "act_1"


def test_verify_webhook_rechaza_lo_indebido():
    _, calls = deliver([(200, {})]); c = calls[0]; h = dict(c.headers); now = 1_800_000_000.0
    with pytest.raises(ValueError): nc.verify_webhook("otro" * 10, h, "POST", "/nyra/webhook?v=1", c.content, now=now, skew=10 ** 12)   # secreto incorrecto
    with pytest.raises(ValueError): nc.verify_webhook(SECRET, h, "POST", "/nyra/webhook?v=1", c.content + b" ", now=now, skew=10 ** 12)  # cuerpo alterado
    with pytest.raises(ValueError): nc.verify_webhook(SECRET, h, "POST", "/otra/ruta", c.content, now=now, skew=10 ** 12)                # ruta distinta
    with pytest.raises(ValueError): nc.verify_webhook(SECRET, h, "POST", "/nyra/webhook?v=1", c.content, now=now + 10 ** 6)               # fuera de ventana
    s = set(); nc.verify_webhook(SECRET, h, "POST", "/nyra/webhook?v=1", c.content, seen=s, now=int(h["x-nyra-timestamp"]))
    with pytest.raises(ValueError): nc.verify_webhook(SECRET, h, "POST", "/nyra/webhook?v=1", c.content, seen=s, now=int(h["x-nyra-timestamp"]))  # repetición


def test_python_y_javascript_firman_igual_y_se_verifican_entre_si():
    args = ["1800000000", "abcdef0123456789", "POST", "/v1/chat?x=1", '{"message":"hola ñ 🌙"}']
    py = nc.sign(SECRET, args[0], args[1], args[2], args[3], args[4].encode())
    js = subprocess.check_output(["node", "-e", "import('%s').then(m=>console.log(m.sign(%s,%s,%s,%s,%s,%s)))" % ((ROOT / "client/nyra_client.mjs").as_posix(), *[json.dumps(x) for x in (SECRET, *args)])], text=True).strip()
    assert py == js, (py, js)
    _, calls = deliver([(200, {})]); c = calls[0]                                   # webhook firmado en Python, verificado por el cliente de Node
    payload = json.dumps({"h": dict(c.headers), "body": c.content.decode(), "now": int(c.headers["x-nyra-timestamp"])})
    code = ("import('%s').then(m=>{const p=JSON.parse(require('fs').readFileSync(0,'utf8'));Date.now=()=>p.now*1000;"
            "console.log(JSON.stringify(m.verifyWebhook(%s,p.h,'POST','/nyra/webhook?v=1',p.body)))})" % ((ROOT / "client/nyra_client.mjs").as_posix(), json.dumps(SECRET)))
    out = json.loads(subprocess.check_output(["node", "-e", code], input=payload, text=True)); assert out["name"] == "luz.encender"


# ───────────── configuración que falla de forma segura ─────────────
def test_config_rechaza_lo_inseguro():
    base = {"secret": "k" * 30, "scopes": ["chat"], "webhook_url": "https://x.test/h"}
    Settings(apps={"a": base}).validate()
    Settings(apps={"a": {**base, "webhook_url": "http://localhost:9000/h"}}).validate()                       # localhost sí puede ser http
    for bad in ({"secret": "corto"}, {"webhook_url": "http://x.test/h"}, {"scopes": ["root"]}, {"actions": {"z": {"risk": "nula"}}}):
        with pytest.raises(ValueError): Settings(apps={"a": {**base, **bad}}).validate()
    with pytest.raises(ValueError): Settings(store="mongo").validate()
    s = Settings.from_env({"APPS_JSON": json.dumps({"a": base}), "STORE": "sqlite", "RATE_PER_MIN": "7"}); assert s.rate_per_min == 7 and "a" in s.apps


# ───────────── contrato de almacenamiento: SQLite y Firestore (simulado) ─────────────
class _Snap:
    def __init__(self, ref, d): self.reference, self._d, self.exists = ref, d, d is not None
    def to_dict(self): return None if self._d is None else json.loads(json.dumps(self._d))
class _Ref:
    def __init__(self, col, id): self.col, self.id = col, id
    def get(self): return _Snap(self, self.col.docs.get(self.id))
    def set(self, d): self.col.docs[self.id] = json.loads(json.dumps(d))
    def update(self, f): self.col.docs[self.id].update(f)
    def delete(self): self.col.docs.pop(self.id, None)
class _Query:
    def __init__(self, col, flt=(), order=None, lim=None): self.col, self.flt, self.order, self.lim = col, flt, order, lim
    def where(self, *a, filter=None):
        f = (filter.field_path, filter.op_string, filter.value) if filter is not None else a
        return _Query(self.col, self.flt + (f,), self.order, self.lim)
    def order_by(self, f): return _Query(self.col, self.flt, f, self.lim)
    def limit(self, n): return _Query(self.col, self.flt, self.order, n)
    def stream(self):
        ops = {"==": lambda a, b: a == b, ">": lambda a, b: a > b, "<": lambda a, b: a < b}
        rows = [(i, d) for i, d in self.col.docs.items() if all(f[0] in d and ops[f[1]](d[f[0]], f[2]) for f in self.flt)]
        if self.order: rows.sort(key=lambda r: r[1][self.order])
        return [_Snap(_Ref(self.col, i), d) for i, d in rows[: self.lim]]
class _Col(_Query):
    def __init__(self): self.docs, self.flt, self.order, self.lim, self.col = {}, (), None, None, self
    def document(self, id): return _Ref(self, id)
class FakeFirestore:
    def __init__(self): self._c = {}
    def collection(self, name): return self._c.setdefault(name, _Col())


@pytest.fixture(params=["sqlite", "firestore"])
def store(request):
    return SqliteStore() if request.param == "sqlite" else FirestoreStore(client=FakeFirestore())


def test_contrato_sesiones_acciones_inbox_y_limpieza(store):
    now = 1_800_000_000.0
    assert store.get_session("s") == [] and (store.put_session("s", [{"r": "u", "t": "hola"}], now) or True) and store.get_session("s")[0]["t"] == "hola"
    a1 = {"id": "act_1", "app": "x", "name": "n", "params": {}, "risk": "low", "status": "pending", "created": now, "expires_at": now + 600}
    a2 = {**a1, "id": "act_2", "created": now + 1}; store.put_action(a2); store.put_action(a1)
    assert [a["id"] for a in store.pending_actions()] == ["act_1", "act_2"]                                 # ordenadas por creación
    assert store.update_action("act_1", status="delivered", detail={"http": 200})["status"] == "delivered" and store.update_action("no", status="x") is None
    assert [a["id"] for a in store.pending_actions()] == ["act_2"] and store.get_action("act_1")["detail"] == {"http": 200} and store.get_action("no") is None
    ids = [store.add_inbox({"kind": "event", "text": str(i)}, now) for i in range(5)]                     # mismo instante: los cursores siguen siendo únicos y crecientes
    ts = [i["ts"] for i in ids]; assert ts == sorted(set(ts))
    assert [i["text"] for i in store.list_inbox(0, 50)] == list("01234") and [i["text"] for i in store.list_inbox(ts[2], 50)] == ["3", "4"] and len(store.list_inbox(0, 2)) == 2


def test_limpieza_borra_solo_lo_viejo(store):
    now = 1_800_000_000.0                                       # lo viejo se crea PRIMERO (el cursor del inbox solo avanza, como el reloj real)
    store.add_inbox({"kind": "event", "text": "vieja"}, now - 15 * 86400); store.put_session("vieja", [{"r": "u", "t": "x"}], now - 8 * 86400)
    store.put_action({"id": "act_v", "app": "x", "name": "n", "params": {}, "risk": "low", "status": "done", "created": now - 8 * 86400, "expires_at": 0})
    store.put_action({"id": "act_p", "app": "x", "name": "n", "params": {}, "risk": "low", "status": "pending", "created": now - 8 * 86400, "expires_at": now - 7 * 86400})      # expiró sin decidirse
    store.put_action({"id": "act_q", "app": "x", "name": "n", "params": {}, "risk": "low", "status": "pending", "created": now - 8 * 86400, "expires_at": now + 100})           # pendiente VIGENTE
    store.add_inbox({"kind": "event", "text": "reciente"}, now); store.put_session("reciente", [{"r": "u", "t": "y"}], now)
    out = store.cleanup(now)
    assert out["sessions"] == 1 and out["inbox"] == 1
    assert store.get_session("vieja") == [] and store.get_session("reciente") and [i["text"] for i in store.list_inbox(0, 99)] == ["reciente"]
    assert out["actions"] == 2 and store.get_action("act_v") is None and store.get_action("act_p") is None      # terminadas y pendientes caducadas
    assert store.get_action("act_q") is not None                                                                  # una pendiente vigente jamás se borra


def test_toda_la_api_funciona_igual_con_firestore_simulado():
    e = make_env(store=FirestoreStore(client=FakeFirestore()))
    a = chat(e, "encender la luz")["action"]; assert a["status"] == "pending"
    assert call(e, "POST", f"/v1/actions/{a['id']}/decision", {"approve": True}, user=True).json()["status"] == "delivered"
    assert call(e, "GET", "/v1/inbox", user=True).json()["items"]


def test_limpieza_automatica_no_rompe_nada():
    e = make_env(); chat(e, "hola"); e.clock.t += 5000; assert chat(e, "otra vez")["reply"]["say"]
