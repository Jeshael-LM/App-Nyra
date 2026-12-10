"""Prueba de punta a punta REAL, sin mocks: arranca uvicorn, levanta una «app externa» que recibe el webhook por HTTP y usa los clientes reales.
    python tests/e2e_local.py"""
import hashlib
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import nyra_client as nc  # noqa: E402

SECRET, USER_TOKEN = "e2e-secreto-" + "z" * 30, "e2e-usuario-" + "u" * 30
free = lambda: (lambda s: (s.bind(("127.0.0.1", 0)), s.getsockname()[1], s.close())[1])(socket.socket())
NP, WP = free(), free()
received, seen = [], set()


class Hook(http.server.BaseHTTPRequestHandler):                  # TU APP: endpoint webhook que verifica la firma de Nyra
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        try:
            action = nc.verify_webhook(SECRET, dict(self.headers), "POST", self.path, body, seen=seen)
        except ValueError as e:
            self.send_response(401); self.end_headers(); self.wfile.write(json.dumps({"error": str(e)}).encode()); return
        received.append(action)
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b'{"ok":true}')


threading.Thread(target=http.server.HTTPServer(("127.0.0.1", WP), Hook).serve_forever, daemon=True).start()
env = {**os.environ, "STORE": "sqlite", "SQLITE_PATH": ":memory:", "NYRA_FAKE_BRAIN": "1", "USER_TOKEN_SHA256": hashlib.sha256(USER_TOKEN.encode()).hexdigest(),
       "APPS_JSON": json.dumps({"mi_app": {"secret": SECRET, "webhook_url": f"http://127.0.0.1:{WP}/nyra/webhook", "scopes": ["chat", "events", "actions"],
                                           "actions": {"luz.encender": {"risk": "low", "desc": "Enciende una luz"}, "puerta.abrir": {"risk": "high", "desc": "Abre la puerta"}}}})}
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory", "--port", str(NP), "--log-level", "warning"], cwd=ROOT, env=env)


me = nc.NyraUser(f"http://127.0.0.1:{NP}", USER_TOKEN)           # el USUARIO (Nyra de escritorio / tu app móvil)
user = me._call


ok = lambda c, t: (print(("  ✔ " if c else "  ✘ ") + t), c or (srv.terminate(), sys.exit(1)))
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{NP}/healthz", timeout=1); break
        except Exception:
            time.sleep(0.2)
    nyra = nc.NyraClient(f"http://127.0.0.1:{NP}", "mi_app", SECRET)
    print("1) tu app (cliente Python) habla con Nyra Cloud por HTTP real")
    r = nyra.chat("quiero encender la luz", session_id="cuarto"); a = r["action"]
    ok(r["reply"]["say"] and a["name"] == "luz.encender" and a["status"] == "pending" and not received, "Nyra propone la acción y NO se ejecuta (pendiente) → " + json.dumps(r["reply"], ensure_ascii=False))
    ok(nyra.action(a["id"])["status"] == "pending", "tu app puede consultar su estado (firmado)")
    print("2) el USUARIO ve el inbox y aprueba")
    ib = me.inbox(); ok([p["id"] for p in ib["pending_actions"]] == [a["id"]], "inbox del usuario con la aprobación pendiente")
    ok(me.inbox()["items"] == [], "el cursor evita repetir lo ya visto")
    d = me.decide(a["id"], True); ok(d["status"] == "delivered" and len(received) == 1, "al aprobar, Nyra Cloud llama a TU webhook por HTTP → " + json.dumps(received[0]))
    ok(received[0]["name"] == "luz.encender" and received[0]["action_id"] == a["id"], "el webhook llegó firmado y TU app lo verificó con verify_webhook")
    print("3) tu app responde el resultado y manda un evento")
    ok(nyra.action_result(a["id"], True, {"luz": "on"})["status"] == "done" and user("GET", f"/v1/actions/{a['id']}")["status"] == "done", "resultado asíncrono → done")
    ok(nyra.event("puerta.abierta", {"zona": "entrada"}, "high")["id"].startswith("in_"), "evento enviado")
    ok(any(i["kind"] == "event" for i in me.inbox()["items"]), "el evento aparece en el inbox (con cursor)")
    ok(me.chat("quiero encender la luz", app="mi_app")["action"]["status"] == "pending", "el usuario también puede chatear con Nyra apuntando a esa app")
    print("4) riesgo alto y seguridad")
    b = nyra.chat("abrir la puerta")["action"]; ok(b["risk"] == "high" and b["status"] == "pending", "«puerta.abrir» queda pendiente")
    try: nc.NyraClient(f"http://127.0.0.1:{NP}", "mi_app", "x" * 40).chat("hola"); ok(False, "firma falsa aceptada")
    except nc.NyraError as e: ok(e.status == 401, f"firma incorrecta → {e}")
    try: urllib.request.urlopen(f"http://127.0.0.1:{NP}/v1/inbox", timeout=5); ok(False, "inbox abierto")
    except urllib.error.HTTPError as e: ok(e.code == 401, "inbox sin token → 401")
    print("5) el cliente de Node (JavaScript) contra el mismo servidor")
    js = ("import('%s').then(async m=>{const n=new m.NyraClient('http://127.0.0.1:%d','mi_app',%s);const r=await n.chat('quiero encender la luz');"
          "console.log(JSON.stringify({say:r.reply.say,act:r.action&&r.action.name,st:r.action&&r.action.status}))})" % ((ROOT / "client/nyra_client.mjs").as_posix(), NP, json.dumps(SECRET)))
    out = json.loads(subprocess.check_output(["node", "-e", js], text=True)); ok(out["act"] == "luz.encender" and out["st"] == "pending", "Node: " + json.dumps(out, ensure_ascii=False))
    print("\nTODO OK: la conexión nube↔nube funciona de punta a punta.")
finally:
    srv.terminate()
