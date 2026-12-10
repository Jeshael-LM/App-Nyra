"""Configuración por variables de entorno (en Cloud Run: secretos / variables del servicio). Falla al arrancar si algo es inseguro."""
import json
import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

SCOPES = {"chat", "events", "actions"}
RISKS = {"low", "medium", "high"}


@dataclass
class Settings:
    apps: dict = field(default_factory=dict)       # {app_id: {secret, webhook_url, scopes, auto_low, actions:{nombre:{risk, desc}}}}
    user_token_sha256: str = ""                    # sha256 (hex) del token del USUARIO: quien aprueba acciones. Las apps NO pueden aprobar.
    gemini_api_key: str = ""
    model: str = "gemini-3.5-flash-lite"
    store: str = "sqlite"                          # sqlite | firestore
    sqlite_path: str = "/tmp/nyra_cloud.db"
    rate_per_min: int = 30
    action_ttl: int = 600                          # segundos que una acción espera aprobación
    max_body: int = 64 * 1024
    skew: int = 300                                # tolerancia de reloj en las firmas (s)
    cleanup_every: int = 600
    fake_brain: bool = False
    docs: bool = False

    @staticmethod
    def from_env(env=None):
        e = os.environ if env is None else env
        s = Settings(
            apps=json.loads(e.get("APPS_JSON", "{}") or "{}"), user_token_sha256=e.get("USER_TOKEN_SHA256", "").strip().lower(),
            gemini_api_key=e.get("GEMINI_API_KEY", "").strip(), model=e.get("NYRA_MODEL", "gemini-3.5-flash-lite"),
            store=e.get("STORE", "sqlite"), sqlite_path=e.get("SQLITE_PATH", "/tmp/nyra_cloud.db"),
            rate_per_min=int(e.get("RATE_PER_MIN", "30")), action_ttl=int(e.get("ACTION_TTL_S", "600")),
            fake_brain=e.get("NYRA_FAKE_BRAIN") == "1", docs=e.get("NYRA_DOCS") == "1")
        s.validate()
        return s

    def validate(self):
        for app_id, c in self.apps.items():
            if len(c.get("secret", "")) < 24:
                raise ValueError(f"app «{app_id}»: el secreto debe tener ≥ 24 caracteres (usa: python -c \"import secrets;print(secrets.token_urlsafe(32))\")")
            if not set(c.get("scopes", [])) <= SCOPES:
                raise ValueError(f"app «{app_id}»: scopes válidos = {sorted(SCOPES)}")
            for name, meta in c.get("actions", {}).items():
                if meta.get("risk", "high") not in RISKS:
                    raise ValueError(f"app «{app_id}», acción «{name}»: risk debe ser {sorted(RISKS)}")
            url = c.get("webhook_url")
            if url:
                u = urlparse(url)
                local = u.hostname in ("localhost", "127.0.0.1")
                if u.scheme != "https" and not local:
                    raise ValueError(f"app «{app_id}»: webhook_url debe ser https:// (solo localhost puede ser http)")
        if self.store not in ("sqlite", "firestore"):
            raise ValueError("STORE debe ser sqlite o firestore")
