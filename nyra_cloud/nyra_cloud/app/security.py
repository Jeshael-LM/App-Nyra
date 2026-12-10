"""Autenticación nube↔nube.
  · Apps  → firma HMAC-SHA256 de cada solicitud (timestamp + nonce + método + ruta + hash del cuerpo): integridad, autenticidad y anti-repetición.
  · Usuario → token Bearer (solo se guarda su sha256). Es el ÚNICO que puede aprobar acciones; una app nunca aprueba lo que ella misma pidió.
Mismo esquema en los dos sentidos: así también se firman los webhooks que Nyra Cloud envía a tu app."""
import hashlib
import hmac
from collections import OrderedDict, deque

H_APP, H_TS, H_NONCE, H_SIG = "x-nyra-app", "x-nyra-timestamp", "x-nyra-nonce", "x-nyra-signature"


def body_hash(body: bytes) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def canonical(ts, nonce, method, path_qs, body: bytes) -> bytes:
    return "\n".join((str(ts), nonce, method.upper(), path_qs, body_hash(body))).encode()


def sign(secret: str, ts, nonce, method, path_qs, body: bytes = b"") -> str:
    return hmac.new(secret.encode(), canonical(ts, nonce, method, path_qs, body), hashlib.sha256).hexdigest()


class AuthError(Exception):
    def __init__(self, status=401, msg="no autorizado"):
        super().__init__(msg)
        self.status, self.msg = status, msg


class NonceCache:
    """Recuerda los nonces ya usados durante la ventana de validez de la firma. En memoria (por instancia); las acciones tienen su propio id único."""

    def __init__(self, ttl=600, maxsize=20000):
        self.ttl, self.maxsize, self._d = ttl, maxsize, OrderedDict()

    def seen_or_add(self, key, now) -> bool:
        while self._d and (next(iter(self._d.values())) < now or len(self._d) >= self.maxsize):
            self._d.popitem(last=False)
        if key in self._d:
            return True
        self._d[key] = now + self.ttl
        return False


class RateLimiter:
    def __init__(self, per_min):
        self.n, self._d = per_min, {}

    def allow(self, key, now) -> bool:
        q = self._d.setdefault(key, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= self.n:
            return False
        q.append(now)
        return True


def verify_signed(secret_of, headers, method, path_qs, body: bytes, now, nonces: NonceCache, skew=300) -> str:
    """Devuelve el app_id si la firma es válida; lanza AuthError si no. secret_of(app_id) -> secreto o None."""
    h = {k.lower(): v for k, v in headers.items()}
    app, ts, nonce, sig = h.get(H_APP), h.get(H_TS), h.get(H_NONCE), h.get(H_SIG)
    if not (app and ts and nonce and sig):
        raise AuthError()
    secret = secret_of(app)
    try:
        tsi = int(ts)
    except ValueError:
        raise AuthError()
    if secret is None or not (8 <= len(nonce) <= 64):
        raise AuthError()
    if abs(now - tsi) > skew:
        raise AuthError(401, "timestamp fuera de la ventana (revisa el reloj de tu servidor)")
    if not hmac.compare_digest(sign(secret, ts, nonce, method, path_qs, body), sig.lower()):
        raise AuthError()
    if nonces.seen_or_add(f"{app}:{nonce}", now):
        raise AuthError(401, "nonce repetido")
    return app


def verify_user(authorization: str | None, expected_sha256: str) -> bool:
    if not expected_sha256 or not authorization or not authorization.lower().startswith("bearer "):
        return False
    token = authorization[7:].strip()
    return hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected_sha256.lower())


ApiError = AuthError        # mismo mecanismo para 404/409/413/422/429: una excepción con código HTTP y mensaje
