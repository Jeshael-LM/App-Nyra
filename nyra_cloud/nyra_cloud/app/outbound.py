"""Nyra Cloud → tu app: entrega de acciones por webhook firmado, con reintentos acotados.
La URL sale de la configuración (de confianza), NUNCA de una solicitud entrante: así no hay SSRF."""
import asyncio
import json
import os
import time

import httpx

from .security import sign


async def deliver(http: httpx.AsyncClient, app_id: str, cfg: dict, action: dict, now_fn=time.time, retries=3, base_delay=0.4):
    """Devuelve (estado, detalle): «delivered» / «done» (la app respondió {"done":true}) / «failed». Reintenta solo errores de red, 5xx y 429."""
    url = cfg.get("webhook_url")
    if not url:
        return "failed", {"error": "la app no tiene webhook_url"}
    body = json.dumps({"action_id": action["id"], "name": action["name"], "params": action["params"], "app": app_id, "requested_at": action["created"]},
                      separators=(",", ":")).encode()
    path_qs = httpx.URL(url).raw_path.decode()
    last = {}
    for i in range(retries):
        ts, nonce = str(int(now_fn())), os.urandom(12).hex()
        headers = {"content-type": "application/json", "x-nyra-app": app_id, "x-nyra-timestamp": ts, "x-nyra-nonce": nonce,
                   "x-nyra-signature": sign(cfg["secret"], ts, nonce, "POST", path_qs, body), "x-nyra-action-id": action["id"]}   # el id permite que tu app deduplique
        try:
            r = await http.post(url, content=body, headers=headers, timeout=8.0)
        except httpx.HTTPError as e:
            last = {"error": e.__class__.__name__}
        else:
            if r.status_code < 300:
                try:
                    res = r.json()
                except ValueError:
                    res = {}
                res = res if isinstance(res, dict) else {}
                return ("done" if res.get("done") else "delivered"), {"http": r.status_code, "response": res}
            last = {"http": r.status_code}
            if r.status_code < 500 and r.status_code != 429:
                return "failed", last
        if i < retries - 1:
            await asyncio.sleep(base_delay * 2 ** i)
    return "failed", last
