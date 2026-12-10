"""Nyra Cloud — API nube↔nube.

   TU APP ──(firmada HMAC)──►  POST /v1/chat      Nyra responde (texto + emoción + gesto) y puede PROPONER una acción de tu app
                              POST /v1/events    tu app avisa de algo (puerta abierta, sensor…) → llega al inbox del usuario
   NYRA CLOUD ──(webhook firmado)──► tu webhook_url   solo cuando la acción está aprobada (o es de riesgo bajo y la app tiene auto_low)
   USUARIO (token Bearer) ──►  GET /v1/inbox · POST /v1/actions/{id}/decision    aprobar/denegar: una app NUNCA aprueba lo suyo
   TU APP ──►  POST /v1/actions/{id}/result   resultado asíncrono de la acción

Arranque:  uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8080"""
import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, field_validator

from .brain import FakeBrain, GeminiBrain
from .config import Settings
from .outbound import deliver
from .security import ApiError, AuthError, NonceCache, RateLimiter, verify_signed, verify_user
from .store import FirestoreStore, SqliteStore

log = logging.getLogger("nyra_cloud")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64, pattern=r"^[\w\-.:]+$")
    app: str | None = Field(default=None, max_length=40)           # solo cuando chatea el USUARIO: a qué app apuntan las acciones
    context: dict | None = None

    @field_validator("context")
    @classmethod
    def _small(cls, v):
        if v is not None and len(json.dumps(v)) > 4000:
            raise ValueError("context demasiado grande (máx. 4 KB)")
        return v


class EventIn(BaseModel):
    type: str = Field(min_length=1, max_length=64)
    data: dict = Field(default_factory=dict)
    importance: Literal["low", "normal", "high"] = "normal"

    @field_validator("data")
    @classmethod
    def _small(cls, v):
        if len(json.dumps(v)) > 8000:
            raise ValueError("data demasiado grande (máx. 8 KB)")
        return v


class DecisionIn(BaseModel):
    approve: bool


class ResultIn(BaseModel):
    ok: bool
    result: dict | None = None


def public_action(a):
    return {k: a.get(k) for k in ("id", "app", "name", "params", "risk", "status", "expires_at")}


def create_app(settings=None, store=None, brain=None, http=None, clock=time.time):
    S = settings or Settings.from_env()
    store = store or (FirestoreStore() if S.store == "firestore" else SqliteStore(S.sqlite_path))
    if brain is None:
        brain = FakeBrain() if (S.fake_brain or not S.gemini_api_key) else GeminiBrain(S.gemini_api_key, S.model)
    nonces, limiter, state = NonceCache(), RateLimiter(S.rate_per_min), {"cleanup": 0.0, "http": http}

    @asynccontextmanager
    async def lifespan(_):
        own = state["http"] is None
        if own:
            state["http"] = httpx.AsyncClient()
        yield
        if own:
            await state["http"].aclose()

    app = FastAPI(title="Nyra Cloud", lifespan=lifespan, docs_url="/docs" if S.docs else None, redoc_url=None, openapi_url="/openapi.json" if S.docs else None)

    @app.exception_handler(AuthError)
    async def _err(_, e: AuthError):
        return JSONResponse({"error": e.msg}, status_code=e.status)

    run = lambda fn, *a, **k: asyncio.to_thread(fn, *a, **k)       # el SDK de Gemini/Firestore es síncrono: fuera del bucle de eventos

    def path_qs(request: Request):
        p = (request.scope.get("raw_path") or request.url.path.encode()).decode()
        qs = request.scope.get("query_string", b"").decode()
        return p + ("?" + qs if qs else "")

    async def read_body(request: Request) -> bytes:
        try:
            if int(request.headers.get("content-length") or 0) > S.max_body:
                raise ApiError(413, "cuerpo demasiado grande")
        except ValueError:
            raise ApiError(400, "content-length inválido")
        body = await request.body()
        if len(body) > S.max_body:
            raise ApiError(413, "cuerpo demasiado grande")
        return body

    def auth_app(request: Request, body: bytes, scope: str) -> str:
        now = clock()
        app_id = verify_signed(lambda a: (S.apps.get(a) or {}).get("secret"), request.headers, request.method, path_qs(request), body, now, nonces, S.skew)
        if scope not in S.apps[app_id].get("scopes", []):
            raise ApiError(403, f"la app no tiene el scope «{scope}»")
        if not limiter.allow(app_id, now):
            raise ApiError(429, "demasiadas solicitudes")
        return app_id

    def is_user(request: Request) -> bool:
        return verify_user(request.headers.get("authorization"), S.user_token_sha256)

    def need_user(request: Request):
        if not is_user(request):
            raise AuthError()
        if not limiter.allow("user", clock()):
            raise ApiError(429, "demasiadas solicitudes")

    def parse(model, body: bytes):
        try:
            return model.model_validate_json(body or b"{}")
        except ValidationError as e:
            raise ApiError(422, "solicitud inválida: " + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3]))

    async def maybe_cleanup():
        now = clock()
        if now - state["cleanup"] > S.cleanup_every:
            state["cleanup"] = now
            try:
                log.info("limpieza: %s", await run(store.cleanup, now))
            except Exception:
                log.exception("limpieza falló")

    def notice(kind, app_id, text, data=None):
        return store.add_inbox({"kind": kind, "app": app_id, "text": text, "data": data or {}}, clock())

    async def dispatch(a, cfg):
        """Entrega la acción aprobada al webhook de la app (firmado) y registra el resultado."""
        status, detail = await deliver(state["http"], a["app"], cfg, a, now_fn=clock)
        a = await run(store.update_action, a["id"], status=status, detail=detail, delivered_at=clock()) or a
        await run(notice, "action", a["app"], f"Acción «{a['name']}»: {status}", {"action_id": a["id"], "status": status})
        return a

    async def new_action(app_id, spec, cfg):
        risk, now = cfg["actions"][spec["name"]].get("risk", "high"), clock()
        a = {"id": "act_" + os.urandom(8).hex(), "app": app_id, "name": spec["name"], "params": spec["params"], "risk": risk,
             "status": "pending", "created": now, "expires_at": now + S.action_ttl}
        await run(store.put_action, a)
        if cfg.get("auto_low") and risk == "low":                   # política explícita de la app + riesgo bajo; nunca para medium/high
            return await dispatch(await run(store.update_action, a["id"], status="approved", decided_by="policy:auto_low"), cfg)
        await run(notice, "approval", app_id, f"Nyra quiere ejecutar «{a['name']}» (riesgo {risk}). ¿Lo apruebas?", {"action_id": a["id"]})
        return a

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "store": S.store, "brain": type(brain).__name__, "apps": len(S.apps)}

    @app.post("/v1/chat")
    async def chat(request: Request):
        body = await read_body(request)
        if request.headers.get("authorization"):                     # el usuario (Nyra de escritorio, tu app móvil con el token del dueño)
            need_user(request)
            inp = parse(ChatIn, body)
            app_id = inp.app if inp.app in S.apps else None
        else:                                                          # otra nube: solicitud firmada
            app_id = auth_app(request, body, "chat")
            inp = parse(ChatIn, body)
        await maybe_cleanup()
        cfg = S.apps.get(app_id) or {}
        actions = cfg.get("actions", {}) if "actions" in cfg.get("scopes", []) else {}
        sid = f"{app_id or 'user'}:{inp.session_id or 'default'}"
        history = await run(store.get_session, sid)
        reply = await run(brain.respond, history, inp.message, actions, inp.context)
        await run(store.put_session, sid, (history + [{"r": "u", "t": inp.message}, {"r": "m", "t": reply["say"]}])[-16:], clock())
        act = await new_action(app_id, reply["action"], cfg) if reply["action"] else None
        return {"session_id": inp.session_id or "default", "reply": {k: reply[k] for k in ("say", "emo", "ges")}, "action": public_action(act) if act else None}

    @app.post("/v1/events", status_code=202)
    async def events(request: Request):
        body = await read_body(request)
        app_id = auth_app(request, body, "events")
        ev = parse(EventIn, body)
        item = await run(notice, "event", app_id, ev.type, {"data": ev.data, "importance": ev.importance})
        return {"id": item["id"]}

    @app.get("/v1/inbox")
    async def inbox(request: Request, since: int = 0, limit: int = 50):
        need_user(request)
        items = await run(store.list_inbox, max(0, since), max(1, min(limit, 100)))
        now = clock()
        pend = [public_action(a) for a in await run(store.pending_actions) if a["expires_at"] > now]
        return {"items": items, "pending_actions": pend, "cursor": items[-1]["ts"] if items else since}

    @app.post("/v1/actions/{aid}/decision")
    async def decision(aid: str, request: Request):
        body = await read_body(request)
        need_user(request)                                           # SOLO el usuario decide; ninguna firma de app sirve aquí
        d = parse(DecisionIn, body)
        a = await run(store.get_action, aid)
        if not a:
            raise ApiError(404, "acción no encontrada")
        if a["status"] != "pending":
            raise ApiError(409, f"la acción ya está en estado «{a['status']}»")
        if clock() > a["expires_at"]:
            await run(store.update_action, aid, status="expired")
            raise ApiError(409, "la acción expiró sin aprobación")
        if not d.approve:
            a = await run(store.update_action, aid, status="denied", decided_by="user", decided_at=clock())
            await run(notice, "action", a["app"], f"Acción «{a['name']}»: denegada", {"action_id": aid, "status": "denied"})
            return public_action(a)
        a = await run(store.update_action, aid, status="approved", decided_by="user", decided_at=clock())
        cfg = S.apps.get(a["app"])
        if not cfg:
            return public_action(await run(store.update_action, aid, status="failed", detail={"error": "app ya no configurada"}))
        return public_action(await dispatch(a, cfg))

    @app.post("/v1/actions/{aid}/result")
    async def result(aid: str, request: Request):
        body = await read_body(request)
        app_id = auth_app(request, body, "actions")
        r = parse(ResultIn, body)
        a = await run(store.get_action, aid)
        if not a or a["app"] != app_id:
            raise ApiError(404, "acción no encontrada")              # no se revela si existe para otra app
        if a["status"] not in ("approved", "delivered", "done", "failed"):
            raise ApiError(409, f"la acción está en estado «{a['status']}»")
        a = await run(store.update_action, aid, status="done" if r.ok else "failed", result=r.result)
        await run(notice, "action", app_id, f"Acción «{a['name']}»: {a['status']}", {"action_id": aid, "status": a["status"]})
        return public_action(a)

    @app.get("/v1/actions/{aid}")
    async def get_action(aid: str, request: Request):
        user = is_user(request)
        app_id = None if user else auth_app(request, b"", "actions")
        a = await run(store.get_action, aid)
        if not a or (app_id and a["app"] != app_id):
            raise ApiError(404, "acción no encontrada")
        return public_action(a)

    return app
