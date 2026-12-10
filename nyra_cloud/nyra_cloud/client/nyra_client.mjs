// Cliente para TU app en JavaScript (Node ≥ 18, sin dependencias). Mismo esquema de firma que nyra_client.py.
//   import { NyraClient, verifyWebhook } from './nyra_client.mjs';
//   const nyra = new NyraClient('https://nyra-cloud-xxxx.run.app', 'mi_app', SECRET);
//   const r = await nyra.chat('enciende la luz del cuarto', { sessionId: 'cuarto' });
//   // webhook (Express): app.post('/nyra/webhook', express.raw({type:'*/*'}), (req,res)=>{ const a = verifyWebhook(SECRET, req.headers, 'POST', req.originalUrl, req.body, SEEN); ...; res.json({ok:true}); })
import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';

export const sign = (secret, ts, nonce, method, pathQs, body = '') =>
  createHmac('sha256', secret)
    .update([String(ts), nonce, method.toUpperCase(), pathQs, createHash('sha256').update(body).digest('hex')].join('\n'))
    .digest('hex');

export class NyraClient {
  constructor(baseUrl, appId, secret) { this.base = baseUrl.replace(/\/$/, ''); this.app = appId; this.secret = secret; }
  async #call(method, path, payload) {
    const body = payload === undefined ? '' : JSON.stringify(payload);
    const ts = String(Math.floor(Date.now() / 1000)), nonce = randomBytes(12).toString('hex');
    const headers = { 'x-nyra-app': this.app, 'x-nyra-timestamp': ts, 'x-nyra-nonce': nonce, 'x-nyra-signature': sign(this.secret, ts, nonce, method, path, body) };
    if (body) headers['content-type'] = 'application/json';
    const r = await fetch(this.base + path, { method, headers, body: body || undefined });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(`${r.status}: ${data.error ?? r.statusText}`), { status: r.status });
    return data;
  }
  chat(message, { sessionId, context } = {}) { return this.#call('POST', '/v1/chat', { message, session_id: sessionId, context }); }
  event(type, data = {}, importance = 'normal') { return this.#call('POST', '/v1/events', { type, data, importance }); }
  action(id) { return this.#call('GET', `/v1/actions/${id}`); }
  actionResult(id, ok, result) { return this.#call('POST', `/v1/actions/${id}/result`, { ok, result }); }
}

export function verifyWebhook(secret, headers, method, pathQs, rawBody, seen = new Set(), skew = 300) {
  const h = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  const body = Buffer.isBuffer(rawBody) ? rawBody.toString('utf8') : rawBody;
  const { 'x-nyra-timestamp': ts, 'x-nyra-nonce': nonce, 'x-nyra-signature': sig } = h;
  if (!ts || !nonce || !sig) throw new Error('faltan cabeceras de firma');
  if (Math.abs(Date.now() / 1000 - Number(ts)) > skew) throw new Error('timestamp fuera de la ventana');
  const exp = Buffer.from(sign(secret, ts, nonce, method, pathQs, body)), got = Buffer.from(String(sig).toLowerCase());
  if (exp.length !== got.length || !timingSafeEqual(exp, got)) throw new Error('firma inválida');
  if (seen.has(nonce)) throw new Error('nonce repetido');
  seen.add(nonce);
  return JSON.parse(body);
}
