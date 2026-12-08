"""
Cliente HTTP para Uber Eats Marketplace API (Order Suite + Store Suite, 1.0.0).

Este módulo es la única puerta de salida hacia Uber. Se apoya exclusivamente en
la librería estándar (`urllib.request`) porque el proyecto no instala `requests`
ni `httpx`, y aplica tres garantías de seguridad:

1. **Aislamiento de tokens por tenant**: la clave de caché del access token se
   deriva del `client_id` (credenciales Fernet del restaurante), del entorno
   (sandbox/producción) y del scope. Dos restaurantes nunca comparten token.
2. **Protección SSRF**: las URLs absolutas recibidas desde fuera (por ejemplo el
   `resource_href` de un webhook) se validan contra una allowlist estricta de
   hosts y de prefijos de ruta antes de abrir conexión. Las *base URLs* del
   cliente también se validan (`validate_uber_base_url`) y solo pueden provenir
   de `settings`; nunca de las credenciales de un tenant.
3. **Precisión monetaria**: los montos `amount_e5` de Uber se convierten siempre
   a `Decimal` cuantizado, nunca a `float`.

Referencia: docs/marketplace/uber-api-spec.md (Order API 1.0.0, Store API 1.0.0).
"""

import hashlib
import hmac
import json
import logging
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Iterable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from django.core.cache import cache
from django.conf import settings

logger = logging.getLogger(__name__)

# ==============================================================================
# Constantes de entorno
# ==============================================================================
PROD_API_BASE_URL = 'https://api.uber.com'
SANDBOX_API_BASE_URL = 'https://test-api.uber.com'
PROD_AUTH_BASE_URL = 'https://auth.uber.com'
SANDBOX_AUTH_BASE_URL = 'https://sandbox-auth.uber.com'

ALLOWED_UBER_API_HOSTS = frozenset({'api.uber.com', 'test-api.uber.com'})
ALLOWED_UBER_AUTH_HOSTS = frozenset({'auth.uber.com', 'sandbox-auth.uber.com'})

# Rutas de recurso que Uber puede enviar en `resource_href` (webhooks / links).
ALLOWED_UBER_PATH_PREFIXES = ('/v1/delivery/', '/v1/eats/', '/v2/eats/')

# Enums documentados por Uber. La lista de deny/cancel reason types combina el
# sample oficial (`ITEM_ISSUE`) con los motivos operativos del POS; cualquier
# valor fuera del conjunto se rechaza antes de llamar a la API.
UBER_DENY_REASON_TYPES = frozenset({
    'ITEM_ISSUE',
    'KITCHEN_CLOSED',
    'CUSTOMER_CALLED_TO_CANCEL',
    'RESTAURANT_TOO_BUSY',
    'ORDER_VALIDATION',
    'STORE_CLOSED',
    'TECHNICAL_FAILURE',
    'POS_NOT_READY',
    'POS_OFFLINE',
    'CAPACITY',
    'ADDRESS',
    'SPECIAL_INSTRUCTIONS',
    'PRICING',
    'UNKNOWN',
    'OTHER',
})

UBER_STORE_STATUSES = frozenset({'ONLINE', 'OFFLINE'})

DEFAULT_ORDER_SCOPE = 'eats.order'
DEFAULT_STORE_SCOPE = 'eats.store eats.store.status.write'
DEFAULT_TIMEOUT_SECONDS = 8.0

# Uber expide tokens de 30 días y limita a 100 peticiones por hora. Se renueva
# con margen de 5 minutos para evitar usar un token que expire en vuelo.
TOKEN_CACHE_MARGIN_SECONDS = 300
TOKEN_CACHE_MIN_TTL_SECONDS = 60

_RFC3339_RE = re.compile(
    r'^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$'
)


# ==============================================================================
# Excepciones
# ==============================================================================
class UberEatsConfigError(Exception):
    """La integración no tiene credenciales o configuración válida para operar."""


class UberEatsAPIError(Exception):
    """Fallo de transporte, HTTP o de parseo al hablar con Uber Eats."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response_body: str = '',
        error_code: str = '',
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_body = response_body or ''
        self.error_code = error_code or ''

    @property
    def is_retryable(self) -> bool:
        """True si tiene sentido reintentar: timeout/red, 408, 429 o 5xx."""
        if self.status_code is None:
            return True
        if self.status_code in (408, 429):
            return True
        return self.status_code >= 500

    def __str__(self) -> str:
        if self.status_code is None:
            return self.message
        return f'{self.message} (HTTP {self.status_code})'


# ==============================================================================
# Helpers independientes del cliente
# ==============================================================================
def verify_webhook_signature(
    raw_body: bytes, signature_header: str, client_secret: str
) -> bool:
    """
    Valida el header `X-Uber-Signature` de un webhook.

    Uber envía HMAC-SHA256 (hex en minúsculas) del cuerpo crudo usando el
    client secret como llave. Devuelve False ante cualquier entrada vacía.
    """
    if not client_secret or not signature_header:
        return False
    if raw_body is None:
        return False
    if isinstance(raw_body, str):
        raw_body = raw_body.encode('utf-8')

    expected = hmac.new(
        client_secret.encode('utf-8'), raw_body, hashlib.sha256
    ).hexdigest()
    provided = str(signature_header).strip().lower()
    return hmac.compare_digest(expected, provided)


def amount_e5_to_decimal(amount_e5: Any) -> Decimal:
    """
    Convierte un monto `amount_e5` de Uber (10^5 unidades) a `Decimal` con 2 decimales.

    >>> amount_e5_to_decimal(12345)
    Decimal('0.12')
    >>> amount_e5_to_decimal('-150000')
    Decimal('-1.50')
    """
    if amount_e5 is None or amount_e5 == '':
        return Decimal('0.00')
    if isinstance(amount_e5, bool):
        raise ValueError('amount_e5 inválido: se recibió un booleano.')
    try:
        # str() en lugar de float(): preserva la aritmética decimal exacta.
        valor = Decimal(str(amount_e5).strip()) / Decimal(100000)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f'amount_e5 inválido: {amount_e5!r}') from exc

    if not valor.is_finite():
        raise ValueError(f'amount_e5 inválido: {amount_e5!r}')
    return valor.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def format_rfc3339(dt_or_str: Any) -> str:
    """Normaliza un datetime (aware o naive) a RFC3339 UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    if isinstance(dt_or_str, datetime):
        if dt_or_str.tzinfo is None:
            dt_or_str = dt_or_str.replace(tzinfo=timezone.utc)
        return dt_or_str.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    if isinstance(dt_or_str, str):
        valor = dt_or_str.strip()
        if not valor:
            raise ValueError('Se esperaba un timestamp RFC3339 no vacío.')
        if not _RFC3339_RE.match(valor):
            raise ValueError(f'Timestamp RFC3339 inválido: {dt_or_str!r}')
        return valor

    raise ValueError(f'Tipo de fecha no soportado: {type(dt_or_str)!r}')


def _host_from_base_url(base_url: str) -> Optional[str]:
    """Extrae el hostname de una base URL configurada, si es https."""
    if not base_url:
        return None
    parsed = urlparse(base_url)
    if parsed.scheme != 'https' or not parsed.hostname:
        return None
    return parsed.hostname


def validate_uber_base_url(url: str, allowed_hosts: Iterable[str]) -> str:
    """
    Valida una base URL de Uber antes de usarla para construir peticiones (anti-SSRF).

    Exige `https`, host dentro de `allowed_hosts`, ausencia de credenciales
    embebidas y devuelve la URL sin la barra final. Lanza `UberEatsConfigError`
    ante cualquier desviación: la base URL jamás puede ser provista por un tenant
    (de lo contrario el cliente enviaría el `client_secret` a un host ajeno).
    """
    if not isinstance(url, str) or not url.strip():
        raise UberEatsConfigError('Base URL de Uber Eats vacía o inválida.')

    valor = url.strip()
    parsed = urlparse(valor)

    if parsed.scheme != 'https':
        raise UberEatsConfigError(f'Solo se permiten base URLs https: {valor!r}')

    if parsed.username or parsed.password:
        raise UberEatsConfigError(
            'Las base URLs con credenciales embebidas no están permitidas.'
        )

    hostname = (parsed.hostname or '').lower()
    if not hostname:
        raise UberEatsConfigError(f'Base URL sin host: {valor!r}')

    permitidos = {(host or '').strip().lower() for host in allowed_hosts or ()}
    if hostname not in permitidos:
        raise UberEatsConfigError(f'Host no autorizado para Uber Eats: {hostname!r}')

    if parsed.query or parsed.fragment:
        raise UberEatsConfigError(
            'La base URL de Uber Eats no admite query string ni fragmento.'
        )

    return valor.rstrip('/')


def _base_url_from_settings(setting_name: str, allowed_hosts: frozenset) -> Optional[str]:
    """
    Lee una base URL desde `settings` (operador de plataforma) y la valida.

    Devuelve `None` cuando el ajuste no existe o está vacío, de modo que el
    cliente caiga en el host oficial según `sandbox`.
    """
    valor = getattr(settings, setting_name, '')
    if not valor:
        return None
    return validate_uber_base_url(valor, allowed_hosts)


def validate_uber_resource_href(
    resource_href: str, extra_allowed_hosts: Optional[Iterable[str]] = None
) -> str:
    """
    Valida una URL absoluta de recurso Uber antes de hacer una petición (anti-SSRF).

    Exige `https`, host en la allowlist de Uber (más, opcionalmente, el host de la
    base URL configurada del tenant) y ruta bajo los prefijos de API conocidos.
    Lanza `ValueError` ante cualquier desviación.
    """
    if not isinstance(resource_href, str) or not resource_href.strip():
        raise ValueError('resource_href vacío o inválido.')

    valor = resource_href.strip()
    parsed = urlparse(valor)

    if parsed.scheme != 'https':
        raise ValueError(f'Solo se permiten URLs https: {valor!r}')

    if parsed.username or parsed.password:
        raise ValueError('Las URLs con credenciales embebidas no están permitidas.')

    hostname = (parsed.hostname or '').lower()
    if not hostname:
        raise ValueError(f'URL sin host: {valor!r}')

    allowed = set(ALLOWED_UBER_API_HOSTS)
    for extra in extra_allowed_hosts or ():
        extra_host = _host_from_base_url(extra) or (extra or '').strip().lower()
        if extra_host:
            allowed.add(extra_host)

    if hostname not in allowed:
        raise ValueError(f'Host no autorizado para Uber Eats: {hostname!r}')

    path = parsed.path or ''
    if not any(path.startswith(prefix) for prefix in ALLOWED_UBER_PATH_PREFIXES):
        raise ValueError(f'Ruta no autorizada para Uber Eats: {path!r}')

    return valor


def _merge_query(url: str, query: Optional[Dict[str, Any]]) -> str:
    """Inyecta/mezcla query params en una URL absoluta respetando los existentes."""
    if not query:
        return url
    parsed = urlparse(url)
    partes = [p for p in (parsed.query, urlencode(query, doseq=True)) if p]
    return urlunparse(parsed._replace(query='&'.join(partes)))


def _body_from_response(raw: bytes) -> Any:
    """Decodifica el cuerpo de respuesta; `{}` si viene vacío (204)."""
    if not raw:
        return {}
    texto = raw.decode('utf-8', errors='replace').strip()
    if not texto:
        return {}
    return json.loads(texto)


# ==============================================================================
# Cliente
# ==============================================================================
class UberEatsClient:
    """Cliente de la API de Uber Eats Marketplace para un tenant concreto."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        sandbox: bool = True,
        api_base_url: Optional[str] = None,
        auth_base_url: Optional[str] = None,
        order_scope: Optional[str] = None,
        store_scope: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        if not client_id or not str(client_id).strip():
            raise UberEatsConfigError('Falta UBER_EATS_CLIENT_ID para la integración.')
        if not client_secret or not str(client_secret).strip():
            raise UberEatsConfigError('Falta UBER_EATS_CLIENT_SECRET para la integración.')

        self.client_id = str(client_id).strip()
        self.client_secret = str(client_secret).strip()
        self.sandbox = bool(sandbox)

        # Anti-SSRF: un host no oficial jamás puede recibir el `client_secret`.
        api_base_url = validate_uber_base_url(
            api_base_url or (SANDBOX_API_BASE_URL if self.sandbox else PROD_API_BASE_URL),
            ALLOWED_UBER_API_HOSTS,
        )
        auth_base_url = validate_uber_base_url(
            auth_base_url or (SANDBOX_AUTH_BASE_URL if self.sandbox else PROD_AUTH_BASE_URL),
            ALLOWED_UBER_AUTH_HOSTS,
        )
        self.api_base_url = api_base_url
        self.auth_base_url = auth_base_url
        self.order_scope = order_scope or DEFAULT_ORDER_SCOPE
        self.store_scope = store_scope or DEFAULT_STORE_SCOPE
        self.timeout = float(timeout) if timeout is not None else DEFAULT_TIMEOUT_SECONDS

    # ------------------------------------------------------------------
    # Construcción desde la integración del tenant
    # ------------------------------------------------------------------
    @classmethod
    def for_integracion(cls, integracion: Any) -> 'UberEatsClient':
        """
        Construye el cliente para una `IntegracionUberEats`.

        Precedencia de credenciales: Fernet del tenant > settings globales.
        """
        credenciales = {}
        if integracion is not None:
            try:
                credenciales = integracion.get_credenciales() or {}
            except Exception:  # pragma: no cover - descifrado defensivo
                logger.warning(
                    'No se pudieron descifrar las credenciales Uber Eats del tenant.',
                    exc_info=True,
                )
                credenciales = {}

        client_id = credenciales.get('client_id') or getattr(
            settings, 'UBER_EATS_CLIENT_ID', ''
        )
        client_secret = credenciales.get('client_secret') or getattr(
            settings, 'UBER_EATS_CLIENT_SECRET', ''
        )

        if integracion is not None:
            sandbox = bool(getattr(integracion, 'sandbox_mode', True))
        else:
            sandbox = bool(getattr(settings, 'UBER_EATS_SANDBOX', True))

        return cls(
            client_id=client_id,
            client_secret=client_secret,
            sandbox=sandbox,
            # Las base URLs NUNCA se leen de las credenciales del tenant: solo del
            # operador de plataforma (`settings`) y validadas contra la allowlist.
            api_base_url=_base_url_from_settings(
                'UBER_EATS_API_BASE_URL', ALLOWED_UBER_API_HOSTS
            ),
            auth_base_url=_base_url_from_settings(
                'UBER_EATS_AUTH_BASE_URL', ALLOWED_UBER_AUTH_HOSTS
            ),
            order_scope=credenciales.get('order_scope')
            or getattr(settings, 'UBER_EATS_ORDER_SCOPE', DEFAULT_ORDER_SCOPE),
            store_scope=credenciales.get('store_scope')
            or getattr(settings, 'UBER_EATS_STORE_SCOPE', DEFAULT_STORE_SCOPE),
            timeout=getattr(settings, 'UBER_EATS_TIMEOUT_SECONDS', DEFAULT_TIMEOUT_SECONDS),
        )

    # ------------------------------------------------------------------
    # OAuth 2.0 (client_credentials)
    # ------------------------------------------------------------------
    def _token_cache_key(self, scope: str) -> str:
        """Clave de caché aislada por cliente, entorno, host de auth y scope."""
        huella = '|'.join((self.client_id, str(self.sandbox), self.auth_base_url, scope))
        digest = hashlib.sha256(huella.encode('utf-8')).hexdigest()
        return f'uber_eats:token:{digest}'

    def get_access_token(self, scope: str, force_refresh: bool = False) -> str:
        """Devuelve un access token válido para `scope`, usando caché cuando aplica."""
        if not scope or not str(scope).strip():
            raise UberEatsConfigError('Se requiere un scope para solicitar el token.')

        cache_key = self._token_cache_key(scope)
        if not force_refresh:
            token_cacheado = cache.get(cache_key)
            if token_cacheado:
                return token_cacheado

        payload = urlencode({
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'grant_type': 'client_credentials',
            'scope': scope,
        }).encode('utf-8')

        request = Request(
            f'{self.auth_base_url}/oauth/v2/token',
            data=payload,
            method='POST',
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'Accept': 'application/json',
            },
        )

        try:
            with urlopen(request, timeout=self.timeout) as response:
                status = getattr(response, 'status', None) or response.getcode()
                raw = response.read()
        except HTTPError as exc:
            cuerpo = self._safe_read(exc)
            error_code, detalle = self._parse_error_body(cuerpo)
            raise UberEatsAPIError(
                f'Uber Eats rechazó la solicitud de token: {detalle or error_code}',
                status_code=exc.code,
                response_body=cuerpo,
                error_code=error_code,
            ) from exc
        except (URLError, OSError) as exc:
            raise UberEatsAPIError(
                f'No se pudo contactar el servidor de autenticación de Uber Eats: {exc}'
            ) from exc

        try:
            data = _body_from_response(raw)
        except ValueError as exc:
            raise UberEatsAPIError(
                'Respuesta de token ilegible de Uber Eats.',
                status_code=status,
                response_body=raw[:500].decode('utf-8', errors='replace'),
            ) from exc

        access_token = data.get('access_token') if isinstance(data, dict) else None
        if not access_token:
            raise UberEatsAPIError(
                'Uber Eats no devolvió access_token.',
                status_code=status,
                response_body=raw[:500].decode('utf-8', errors='replace'),
            )

        try:
            expires_in = int(data.get('expires_in') or 0)
        except (TypeError, ValueError):
            expires_in = 0

        ttl = max(TOKEN_CACHE_MIN_TTL_SECONDS, expires_in - TOKEN_CACHE_MARGIN_SECONDS)
        cache.set(cache_key, access_token, ttl)
        return access_token

    # ------------------------------------------------------------------
    # Transporte
    # ------------------------------------------------------------------
    @staticmethod
    def _safe_read(exception: Any) -> str:
        """Lee el cuerpo de un HTTPError sin propagar errores de I/O."""
        try:
            raw = exception.read()
        except Exception:  # pragma: no cover - cuerpos rotos
            return ''
        if not raw:
            return ''
        return raw.decode('utf-8', errors='replace')

    @staticmethod
    def _parse_error_body(cuerpo: str) -> Any:
        """Extrae `code` y `message` del cuerpo de error estándar de Uber."""
        if not cuerpo:
            return ('', '')
        try:
            data = json.loads(cuerpo)
        except ValueError:
            return ('', cuerpo[:200])
        if not isinstance(data, dict):
            return ('', cuerpo[:200])
        return (str(data.get('code') or ''), str(data.get('message') or ''))

    def _build_url(self, path_or_url: str, allow_absolute_url: bool) -> str:
        """Resuelve rutas relativas contra `api_base_url` y valida URLs absolutas."""
        if path_or_url.startswith('https://') or '://' in path_or_url:
            if not allow_absolute_url:
                raise UberEatsAPIError(
                    'URL absoluta rechazada: no está permitida en esta operación.'
                )
            return validate_uber_resource_href(
                path_or_url, extra_allowed_hosts=[self.api_base_url]
            )
        if not path_or_url.startswith('/'):
            raise UberEatsAPIError(f'Ruta relativa inválida: {path_or_url!r}')
        return f'{self.api_base_url}{path_or_url}'

    def _request(
        self,
        method: str,
        path_or_url: str,
        scope: str,
        body: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        allow_absolute_url: bool = False,
    ) -> Dict[str, Any]:
        """
        Ejecuta una petición autenticada contra la API de Uber Eats.

        Reintenta una sola vez (con token nuevo) si la API responde 401.
        """
        url = _merge_query(self._build_url(path_or_url, allow_absolute_url), query)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')

        for intento in (1, 2):
            token = self.get_access_token(scope, force_refresh=(intento == 2))
            headers = {
                'Authorization': f'Bearer {token}',
                'Accept': 'application/json',
            }
            if payload is not None:
                headers['Content-Type'] = 'application/json'

            request = Request(
                url, data=payload, method=method.upper(), headers=headers
            )

            try:
                with urlopen(request, timeout=self.timeout) as response:
                    status = getattr(response, 'status', None) or response.getcode()
                    raw = response.read()
            except HTTPError as exc:
                if exc.code == 401 and intento == 1:
                    logger.info('Token Uber Eats expirado; renovando y reintentando.')
                    continue
                cuerpo = self._safe_read(exc)
                error_code, detalle = self._parse_error_body(cuerpo)
                raise UberEatsAPIError(
                    detalle or f'Uber Eats respondió {exc.code} en {method.upper()} {url}',
                    status_code=exc.code,
                    response_body=cuerpo,
                    error_code=error_code,
                ) from exc
            except (URLError, OSError) as exc:
                raise UberEatsAPIError(
                    f'Error de red al llamar a Uber Eats ({method.upper()} {url}): {exc}'
                ) from exc

            if status == 204:
                return {}
            try:
                return _body_from_response(raw) or {}
            except ValueError as exc:
                raise UberEatsAPIError(
                    'Respuesta ilegible de Uber Eats.',
                    status_code=status,
                    response_body=raw[:500].decode('utf-8', errors='replace'),
                ) from exc

        # Inalcanzable: el bucle retorna o lanza en la primera o segunda vuelta.
        raise UberEatsAPIError('Uber Eats no respondió tras reintentar.')  # pragma: no cover

    # ------------------------------------------------------------------
    # Order Suite (scope `eats.order`)
    # ------------------------------------------------------------------
    @staticmethod
    def _order_path(order_id: str, suffix: str = '') -> str:
        if not order_id or not str(order_id).strip():
            raise ValueError('order_id es obligatorio.')
        return f'/v1/delivery/order/{quote(str(order_id).strip(), safe="")}{suffix}'

    def get_order(
        self,
        order_id: str,
        expand: str = 'carts,payment,deliveries',
        resource_href: Optional[str] = None,
    ) -> dict:
        """
        Obtiene el detalle de una orden.

        Si se pasa `resource_href` (por ejemplo el de un webhook) se valida contra
        la allowlist y se garantiza que el `expand` viaje en la query string.
        """
        if resource_href:
            url = validate_uber_resource_href(
                resource_href, extra_allowed_hosts=[self.api_base_url]
            )
            query = None
            if expand:
                parsed = urlparse(url)
                existentes = {
                    par.strip().split('=')[0]
                    for par in (parsed.query or '').split('&')
                    if par.strip()
                }
                if 'expand' not in existentes:
                    query = {'expand': expand}
            return self._request(
                'GET', url, scope=self.order_scope, query=query, allow_absolute_url=True
            )

        return self._request(
            'GET',
            self._order_path(order_id),
            scope=self.order_scope,
            query={'expand': expand} if expand else None,
        )

    def list_orders(
        self,
        store_id: str,
        states: Optional[Any] = None,
        statuses: Optional[Any] = None,
        expand: str = 'carts,payment,deliveries',
        page_size: int = 50,
        next_page_token: Optional[str] = None,
    ) -> dict:
        """Lista las órdenes de una tienda (máximo 50 por página)."""
        if not store_id or not str(store_id).strip():
            raise ValueError('store_id es obligatorio.')

        query: Dict[str, Any] = {}
        if expand:
            query['expand'] = expand
        if states:
            query['state'] = (
                ','.join(states) if isinstance(states, (list, tuple, set)) else str(states)
            )
        if statuses:
            query['status'] = (
                ','.join(statuses)
                if isinstance(statuses, (list, tuple, set))
                else str(statuses)
            )
        if page_size:
            query['page_size'] = int(page_size)
        if next_page_token:
            query['next_page_token'] = next_page_token

        return self._request(
            'GET',
            f'/v1/delivery/store/{quote(str(store_id).strip(), safe="")}/orders',
            scope=self.order_scope,
            query=query,
        )

    def accept_order(
        self,
        order_id: str,
        ready_for_pickup_time: Optional[Any] = None,
        external_reference_id: Optional[str] = None,
        accepted_by: Optional[str] = None,
        order_pickup_instructions: Optional[str] = None,
    ) -> dict:
        """Acepta una orden, informando opcionalmente el tiempo de preparación."""
        body: Dict[str, Any] = {}
        if ready_for_pickup_time is not None:
            body['ready_for_pickup_time'] = format_rfc3339(ready_for_pickup_time)
        if external_reference_id is not None:
            body['external_reference_id'] = str(external_reference_id)
        if accepted_by is not None:
            body['accepted_by'] = str(accepted_by)
        if order_pickup_instructions is not None:
            body['order_pickup_instructions'] = str(order_pickup_instructions)

        return self._request(
            'POST',
            self._order_path(order_id, '/accept'),
            scope=self.order_scope,
            body=body,
        )

    @staticmethod
    def _build_reason(
        reason_type: str,
        info: str,
        client_error_code: Optional[Any],
        invalid_items: Optional[Iterable[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """Construye el objeto `deny_reason` / `cancellation_reason` validado."""
        tipo = str(reason_type or '').strip().upper()
        if tipo not in UBER_DENY_REASON_TYPES:
            raise ValueError(f'reason_type inválido para Uber Eats: {reason_type!r}')

        razon: Dict[str, Any] = {'type': tipo, 'info': info or ''}
        if client_error_code is not None:
            # Uber documenta este campo como string: coercionar evita un 400.
            razon['client_error_code'] = str(client_error_code)
        if invalid_items:
            razon['item_metadata'] = {'invalid_item': list(invalid_items)}
        return razon

    def deny_order(
        self,
        order_id: str,
        reason_type: str = 'OTHER',
        info: str = '',
        client_error_code: Optional[Any] = None,
        invalid_items: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> dict:
        """Rechaza una orden con un motivo validado."""
        return self._request(
            'POST',
            self._order_path(order_id, '/deny'),
            scope=self.order_scope,
            body={
                'deny_reason': self._build_reason(
                    reason_type, info, client_error_code, invalid_items
                )
            },
        )

    def cancel_order(
        self,
        order_id: str,
        reason_type: str = 'OTHER',
        info: str = '',
        client_error_code: Optional[Any] = None,
        invalid_items: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> dict:
        """Cancela una orden ya aceptada (Uber responde 204 sin cuerpo)."""
        return self._request(
            'POST',
            self._order_path(order_id, '/cancel'),
            scope=self.order_scope,
            body={
                'cancellation_reason': self._build_reason(
                    reason_type, info, client_error_code, invalid_items
                )
            },
        )

    def mark_order_ready(self, order_id: str) -> dict:
        """Marca la orden como lista para recolección por el repartidor."""
        return self._request(
            'POST',
            self._order_path(order_id, '/ready'),
            scope=self.order_scope,
            body={},
        )

    def update_ready_time(self, order_id: str, ready_for_pickup_time: Any) -> dict:
        """Actualiza el tiempo estimado de recolección de una orden aceptada."""
        return self._request(
            'POST',
            self._order_path(order_id, '/update-ready-time'),
            scope=self.order_scope,
            body={'ready_for_pickup_time': format_rfc3339(ready_for_pickup_time)},
        )

    # ------------------------------------------------------------------
    # Store Suite (scope `eats.store eats.store.status.write`)
    # ------------------------------------------------------------------
    @staticmethod
    def _store_path(store_id: str, suffix: str = '') -> str:
        if not store_id or not str(store_id).strip():
            raise ValueError('store_id es obligatorio.')
        return f'/v1/delivery/store/{quote(str(store_id).strip(), safe="")}{suffix}'

    def get_store_status(self, store_id: str) -> dict:
        """Consulta la disponibilidad (online/offline) de la tienda."""
        return self._request(
            'GET', self._store_path(store_id, '/status'), scope=self.store_scope
        )

    def set_store_status(
        self,
        store_id: str,
        status: str,
        reason: str = '',
        is_offline_until: Optional[Any] = None,
    ) -> dict:
        """Pone la tienda ONLINE/OFFLINE (pausa) en Uber Eats."""
        valor = str(status or '').strip().upper()
        if valor not in UBER_STORE_STATUSES:
            raise ValueError(f'status inválido para Uber Eats: {status!r}')

        body: Dict[str, Any] = {'status': valor}
        if reason:
            body['reason'] = str(reason)
        if is_offline_until is not None:
            body['is_offline_until'] = format_rfc3339(is_offline_until)

        return self._request(
            'POST',
            self._store_path(store_id, '/update-store-status'),
            scope=self.store_scope,
            body=body,
        )

    def get_store_details(self, store_id: str) -> dict:
        """Recupera la ficha completa de la tienda (horarios, contacto, config)."""
        return self._request(
            'GET', self._store_path(store_id), scope=self.store_scope
        )
