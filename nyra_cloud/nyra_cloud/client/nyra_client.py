"""Cliente para TU app (la otra nube). Sin dependencias: solo la biblioteca estándar.

    from nyra_client import NyraClient, verify_webhook
    nyra = NyraClient("https://nyra-cloud-xxxx.run.app", "mi_app", SECRET)
    r = nyra.chat("enciende la luz del cuarto", session_id="cuarto")
    print(r["reply"]["say"], r["action"])            # si hay acción, queda «pending» hasta que el USUARIO la apruebe

    # En el endpoint webhook de tu app (el que pusiste como webhook_url):
    action = verify_webhook(SECRET, headers, "POST", request_path_with_query, raw_body, seen=SEEN)
    # → {"action_id":..., "name":"luz.encender", "params":{...}}  (lanza ValueError si la firma no es válida)
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request


def sign(secret, ts, nonce, method, path_qs, body=b""):
    canon = "\n".join((str(ts), nonce, method.upper(), path_qs, hashlib.sha256(body or b"").hexdigest())).encode()
    return hmac.new(secret.encode(), canon, hashlib.sha256).hexdigest()


class NyraError(Exception):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


class NyraClient:
    def __init__(self, base_url, app_id, secret, timeout=20):
        self.base, self.app, self.secret, self.timeout = base_url.rstrip("/"), app_id, secret, timeout

    def _call(self, method, path, payload=None):
        body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b""
        ts, nonce = str(int(time.time())), os.urandom(12).hex()
        headers = {"x-nyra-app": self.app, "x-nyra-timestamp": ts, "x-nyra-nonce": nonce,
                   "x-nyra-signature": sign(self.secret, ts, nonce, method, path, body)}
        if body:
            headers["content-type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=body or None, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = e.reason
            raise NyraError(e.code, msg)

    def chat(self, message, session_id=None, context=None):
        return self._call("POST", "/v1/chat", {k: v for k, v in (("message", message), ("session_id", session_id), ("context", context)) if v is not None})

    def event(self, type, data=None, importance="normal"):
        return self._call("POST", "/v1/events", {"type": type, "data": data or {}, "importance": importance})

    def action(self, action_id):
        return self._call("GET", f"/v1/actions/{action_id}")

    def action_result(self, action_id, ok, result=None):
        return self._call("POST", f"/v1/actions/{action_id}/result", {"ok": ok, "result": result})


def verify_webhook(secret, headers, method, path_qs, body, seen=None, now=None, skew=300):
    """Verifica un webhook de Nyra Cloud. `seen`: un set compartido para rechazar repeticiones (nonce). Devuelve el JSON de la acción."""
    h = {k.lower(): v for k, v in headers.items()}
    ts, nonce, sig = h.get("x-nyra-timestamp"), h.get("x-nyra-nonce"), h.get("x-nyra-signature")
    if not (ts and nonce and sig):
        raise ValueError("faltan cabeceras de firma")
    if abs((now if now is not None else time.time()) - int(ts)) > skew:
        raise ValueError("timestamp fuera de la ventana")
    if not hmac.compare_digest(sign(secret, ts, nonce, method, path_qs, body), sig.lower()):
        raise ValueError("firma inválida")
    if seen is not None:
        if nonce in seen:
            raise ValueError("nonce repetido")
        seen.add(nonce)
    return json.loads(body)


class NyraUser:
    """Cliente del USUARIO (Nyra de escritorio, tu app móvil con el token del dueño): ve el inbox y aprueba o deniega acciones.
    El token NO es el secreto de ninguna app: solo él puede aprobar. Consulta el inbox cada 15–30 s (cuida la cuota gratuita de lecturas)."""

    def __init__(self, base_url, token, timeout=20):
        self.base, self.token, self.timeout, self.cursor = base_url.rstrip("/"), token, timeout, 0

    def _call(self, method, path, payload=None):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(payload).encode() if payload is not None else None,
                                     headers={"authorization": "Bearer " + self.token, "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = e.reason
            raise NyraError(e.code, msg)

    def inbox(self):
        """Elementos nuevos desde la última consulta + acciones pendientes de aprobar."""
        j = self._call("GET", f"/v1/inbox?since={self.cursor}")
        self.cursor = j["cursor"]
        return j

    def decide(self, action_id, approve):
        return self._call("POST", f"/v1/actions/{action_id}/decision", {"approve": bool(approve)})

    def chat(self, message, app=None, session_id=None):
        return self._call("POST", "/v1/chat", {k: v for k, v in (("message", message), ("app", app), ("session_id", session_id)) if v is not None})
