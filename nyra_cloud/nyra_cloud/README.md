# Nyra Cloud — conexión nube↔nube

Una API pequeña y segura para que **Nyra en la nube** y **tu app externa** se hablen entre sí.

```
   TU APP (otra nube) ──── firmada HMAC ────►  POST /v1/chat            Nyra responde (texto + emoción + gesto) y puede PROPONER una acción
                                               POST /v1/events          tu app avisa de algo → cae al inbox del usuario
   NYRA CLOUD ──── webhook firmado ────► tu webhook_url                 SOLO si la acción está aprobada (o es riesgo bajo y la app tiene auto_low)
   USUARIO (token Bearer) ────►  GET /v1/inbox · POST /v1/actions/{id}/decision        aprobar / denegar
   TU APP ────►  POST /v1/actions/{id}/result                           resultado asíncrono (opcional)
```

**Principio de diseño:** Nyra *propone*, el usuario *decide*. Una app nunca aprueba lo que ella misma pidió, y lo de riesgo `medium`/`high` jamás se ejecuta solo.

## 1. Servidor gratuito elegido: Google Cloud Run + Firestore
Datos verificados en la documentación oficial (nov 2026; los planes cambian, confirma antes de depender de ellos):

| Servicio | Capa gratuita permanente |
|---|---|
| **Cloud Run** | 2 M solicitudes, 180 000 vCPU-s y 360 000 GiB-s al mes; escala a cero; HTTPS incluido |
| **Firestore** | 1 GiB, 50 000 lecturas, 20 000 escrituras y 20 000 borrados **al día**; una sola base gratuita por proyecto. El borrado automático (TTL) **no** es gratis → la limpieza la hace el código |

**Por qué este y no otro**
- Un webhook entre nubes necesita responder rápido: Cloud Run despierta en segundos; **Render gratis** se duerme a los 15 min y tarda ~1 min (los reintentos fallarían), su disco se borra y su Postgres gratuito caduca a los 30 días.
- **Fly.io y Railway** ya no tienen plan gratuito real.
- Firestore guarda las aprobaciones pendientes aunque la instancia se apague.

**Lo que NO es gratis (y cómo está resuelto)**
- Una conexión abierta 24/7 (SSE/WebSocket) mantiene la instancia «activa» y agota los vCPU-s en ~100 h. Por eso **no hay streaming**: el usuario consulta `GET /v1/inbox` cada 15–30 s (≈ 5 760 consultas/día × 2 lecturas ≈ 11 500 de las 50 000 lecturas diarias).
- **Requiere cuenta de facturación con tarjeta.** No cobra mientras estés dentro de la capa gratuita, pero los presupuestos de Google **avisan, no frenan el gasto**. Protección: `--max-instances 2` (tope duro de escala), nada de instancias mínimas, y una alerta de presupuesto de 1 USD.
- Gemini se factura aparte, con tu clave: usa el modelo ligero (`gemini-3.5-flash-lite`) y revisa tus límites en la página de precios.
- Estimación de una charla: ≈ 1 lectura y 5 escrituras de Firestore → miles de charlas al día caben en la cuota.

**Sin tarjeta:** el mismo código corre en Render (gratis) con `STORE=sqlite`, pero las aprobaciones pendientes se pierden al dormirse y el primer webhook tarda ~1 min. Sirve para pruebas, no para uso diario.

## 2. Probarlo en tu PC (sin nube, sin claves)
```bash
pip install -r requirements.txt pytest
python -m pytest tests -q          # 26 pruebas
python tests/e2e_local.py          # servidor uvicorn REAL + «tu app» recibiendo el webhook + clientes Python y Node
```
Para usarlo en local con tu propia app: copia `.env.example`, ajusta `APPS_JSON` y arranca
`uvicorn app.main:create_app --factory --port 8080`. Con `NYRA_FAKE_BRAIN=1` no gasta Gemini (reconoce verbos en infinitivo: «encender la luz»).

## 3. Despliegue paso a paso
```bash
# 0) Genera tus secretos
python -c "import secrets;print(secrets.token_urlsafe(32))"                                   # secreto de cada app (≥ 24 caracteres)
python -c "import secrets,hashlib;t=secrets.token_urlsafe(32);print('TOKEN:',t);print('SHA256:',hashlib.sha256(t.encode()).hexdigest())"
#   → el TOKEN es del usuario (guárdalo en tu gestor de contraseñas); al servidor solo va el SHA256.

# 1) Proyecto + facturación (consola: Billing → vincular tarjeta) y APIs
gcloud auth login && gcloud config set project TU_PROYECTO
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com firestore.googleapis.com secretmanager.googleapis.com

# 2) Firestore (base por defecto, misma región que Cloud Run; la ubicación NO se puede cambiar después)
gcloud firestore databases create --location=us-central1

# 3) Secretos (APPS_JSON como en .env.example, con tus secretos reales)
printf '%s' "$APPS_JSON"        | gcloud secrets create nyra-apps       --data-file=-
printf '%s' "$GEMINI_API_KEY"   | gcloud secrets create nyra-gemini-key --data-file=-
printf '%s' "$USER_TOKEN_SHA"   | gcloud secrets create nyra-user-sha   --data-file=-

# 4) Cuenta de servicio con lo mínimo
gcloud iam service-accounts create nyra-run
SA=nyra-run@TU_PROYECTO.iam.gserviceaccount.com
gcloud projects add-iam-policy-binding TU_PROYECTO --member=serviceAccount:$SA --role=roles/datastore.user
for s in nyra-apps nyra-gemini-key nyra-user-sha; do gcloud secrets add-iam-policy-binding $s --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor; done

# 5) Desplegar (construye con el Dockerfile). --allow-unauthenticated porque la autenticación es la firma HMAC de cada solicitud
gcloud run deploy nyra-cloud --source . --region us-central1 --service-account $SA --allow-unauthenticated \
  --max-instances 2 --concurrency 40 --cpu 1 --memory 512Mi --timeout 60 \
  --set-env-vars STORE=firestore,NYRA_MODEL=gemini-3.5-flash-lite \
  --set-secrets APPS_JSON=nyra-apps:latest,GEMINI_API_KEY=nyra-gemini-key:latest,USER_TOKEN_SHA256=nyra-user-sha:latest
```
Después: en la consola de Facturación crea una **alerta de presupuesto** (1 USD, avisos al 50 % y 100 %). Comprueba con `curl https://TU-URL/healthz` → `{"ok":true,"store":"firestore","brain":"GeminiBrain",…}` (si dice `FakeBrain`, falta la clave de Gemini).

## 4. Contrato (lenguaje‑agnóstico)
**Firma de cada solicitud de tu app** (cabeceras `x-nyra-app`, `x-nyra-timestamp`, `x-nyra-nonce`, `x-nyra-signature`):
```
signature = HMAC_SHA256_hex( secreto,  timestamp + "\n" + nonce + "\n" + MÉTODO + "\n" + ruta_con_query + "\n" + SHA256_hex(cuerpo) )
```
Ventana de ±300 s (¡mantén tu reloj con NTP!), nonce único de 8–64 caracteres, comparación en tiempo constante. **Los webhooks que Nyra te manda usan exactamente el mismo esquema** con tu secreto (más `x-nyra-action-id` para deduplicar). Las implementaciones de referencia son `client/nyra_client.py` y `client/nyra_client.mjs` (verificado: producen la misma firma byte a byte).

| Ruta | Quién | Qué hace |
|---|---|---|
| `POST /v1/chat` | app (scope `chat`) o usuario | `{message, session_id?, context?, app?}` → `{reply:{say,emo,ges}, action:{id,name,params,risk,status}\|null}` |
| `POST /v1/events` | app (`events`) | `{type, data, importance}` → 202; llega al inbox |
| `GET /v1/inbox?since=` | usuario | elementos nuevos + acciones pendientes + `cursor` |
| `POST /v1/actions/{id}/decision` | **solo usuario** | `{approve: bool}`; al aprobar se entrega el webhook |
| `POST /v1/actions/{id}/result` | app dueña (`actions`) | `{ok, result?}` → `done` / `failed` |
| `GET /v1/actions/{id}` | app dueña o usuario | estado |

Estados de una acción: `pending → approved → delivered → done` · `denied` · `expired` (10 min sin decidir) · `failed`. Tu webhook puede responder `{"done": true}` para pasar directo a `done`.
**Registrar acciones:** en `APPS_JSON`, por app: `actions: {"luz.encender": {"risk":"low","desc":"...","params":{...}}}`. Nyra solo puede proponer las que listes; `auto_low:true` ejecuta sin preguntar **solo** las de riesgo `low`.

## 5. Seguridad (resumen)
- HMAC con timestamp + nonce + hash del cuerpo y de la ruta: cualquier cambio en tránsito, o repetición, se rechaza.
- Aprobación humana con un token **distinto** del secreto de las apps; el servidor guarda solo su SHA‑256.
- La URL del webhook sale de la configuración, nunca de la solicitud (sin SSRF); `https://` obligatorio (solo `localhost` puede ser http).
- La salida del modelo se valida (emoción/gesto de listas cerradas, acción solo si está permitida, parámetros acotados). El `context` y los eventos se tratan como **datos**, no instrucciones.
- Límite de tamaño (64 KB), límite de solicitudes por app, `/docs` cerrado por defecto, errores sin detalles internos.
- **Rotar un secreto:** añade la app con otro id y secreto nuevo (`mi_app_v2`), migra tu app y borra la anterior. No pegues secretos en chats ni en código compartido.

## 6. Qué está probado y qué no
**Probado** (26 pruebas + prueba de punta a punta con uvicorn real): firmas y rechazos, repetición, ventana de tiempo, alteración de cuerpo/query, scopes, límites, aprobación/denegación/expiración, que una app no pueda aprobar, auto_low solo en riesgo bajo, reintentos del webhook (5xx/429 sí, 4xx no), firma Python ↔ Node idéntica, validación de la salida del modelo, y el contrato de almacenamiento en SQLite y en un **Firestore simulado**.
**NO probado** (necesita tus cuentas): Firestore real, Gemini real, la construcción del Docker, y el despliegue en Cloud Run. Si algo falla en ese paso, el primer sitio donde mirar es `gcloud run services logs read nyra-cloud`.
**Límites conocidos:** el cache de nonces y el límite de solicitudes son por instancia (con `--max-instances 2` un atacante con una firma capturada podría repetirla una vez en la otra instancia dentro de la ventana de 5 min; el `action_id` único evita acciones duplicadas); dos aprobaciones simultáneas podrían entregar el webhook dos veces (tu app debe deduplicar por `x-nyra-action-id`); los eventos reenviados por reintento de tu app pueden duplicarse (incluye tu propio id en `data`).

## 7. Siguientes pasos naturales
Conectar Nyra de escritorio (`NyraUser.inbox()` + `decide()` ya están en `client/nyra_client.py`); un módulo de integración con Google Home (su «cloud‑to‑cloud» es otro protocolo: SYNC/QUERY/EXECUTE con OAuth) o WhatsApp, siempre pasando por la misma aprobación.
