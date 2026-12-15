"""
MainchApp/env_config.py: Utilidades puras (solo stdlib) para el aislamiento de
entornos: carga de `.env` local, resolución de APP_ENV y guardrails de BD.

Reglas:
- Nunca sobreescribe variables de entorno ya definidas.
- En Vercel (VERCEL=1) los archivos `.env` NO se leen: la configuración proviene
  exclusivamente de las variables del proyecto.
- Funciones puras respecto a `environ` (inyectado) para permitir tests unitarios.
"""
from __future__ import annotations

from pathlib import Path
from typing import Mapping, MutableMapping, Optional
from urllib.parse import urlparse

_TRUE_VALUES = {"1", "true", "t", "yes", "on"}
_FALSE_VALUES = {"0", "false", "f", "no", "off"}

# Hosts considerados "locales" (no requieren TLS hacia PostgreSQL).
_LOCAL_DB_HOSTS = {
    "localhost",
    "127.0.0.1",
    "::1",
    "db",
    "postgres",
    "host.docker.internal",
}

_APP_ENV_ALIASES = {
    "prod": "production",
    "production": "production",
    "preview": "staging",
    "staging": "staging",
    "dev": "local",
    "development": "local",
    "local": "local",
    "test": "test",
}

_VERCEL_ENV_MAP = {
    "production": "production",
    "preview": "staging",
    "development": "local",
}


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    """Interpreta un valor booleano textual. Vacío/None -> `default`."""
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if not normalized:
        return default
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    return default


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def load_dotenv_file(dotenv_path: Path, environ: MutableMapping[str, str]) -> int:
    """
    Carga un archivo `.env` en `environ` sin sobreescribir claves existentes.

    Se omite por completo (sin tocar disco) cuando `VERCEL` está definido o
    `SKIP_DOTENV` es verdadero.

    Retorna el número de claves cargadas.
    """
    if environ.get("VERCEL"):
        return 0
    if parse_bool(environ.get("SKIP_DOTENV"), False):
        return 0

    path = Path(dotenv_path)
    if not path.exists() or not path.is_file():
        return 0

    loaded = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = _strip_quotes(value.strip())
        if key not in environ:
            loaded += 1
        environ.setdefault(key, value)
    return loaded


def resolve_app_env(environ: Mapping[str, str]) -> str:
    """
    Determina el entorno lógico de la aplicación.

    Prioridad: `APP_ENV` explícito > `VERCEL_ENV` > `'local'`.
    """
    explicit = (environ.get("APP_ENV") or "").strip().lower()
    if explicit:
        return _APP_ENV_ALIASES.get(explicit, explicit)

    vercel_env = (environ.get("VERCEL_ENV") or "").strip().lower()
    if vercel_env:
        return _VERCEL_ENV_MAP.get(vercel_env, "local")

    return "local"


def should_require_db_ssl(database_url: str, environ: Mapping[str, str]) -> bool:
    """
    Decide si la conexión PostgreSQL debe exigir SSL.

    `DB_SSL_REQUIRE` explícito manda; si no, SQLite y hosts locales no exigen
    SSL y cualquier host remoto (Supabase, Render, Railway, ...) sí.
    """
    override = environ.get("DB_SSL_REQUIRE")
    if override is not None and override.strip() != "":
        return parse_bool(override, default=True)

    url = (database_url or "").strip()
    if url.startswith("sqlite"):
        return False

    try:
        hostname = (urlparse(url).hostname or "").lower()
    except ValueError:
        hostname = ""
    if hostname in _LOCAL_DB_HOSTS:
        return False

    return True


def should_require_postgres(environ: Mapping[str, str]) -> bool:
    """
    Indica si la ausencia de PostgreSQL debe abortar el arranque.

    `REQUIRE_POSTGRES` explícito manda. En Vercel (VERCEL definido) se exige
    siempre; en local queda opt-in para no romper tests sin Postgres.
    """
    override = environ.get("REQUIRE_POSTGRES")
    if override is not None and override.strip() != "":
        return parse_bool(override, default=False)

    return bool(environ.get("VERCEL"))
