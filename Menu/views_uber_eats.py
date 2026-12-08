"""
Menu/views_uber_eats.py: Endpoints HTTP de la integración Uber Eats Marketplace (Fase 4).

Expone la capa de servicio (`Menu.services.uber_eats_service`) hacia el POS y hacia
la red de Uber:

1. `POST /api/integrations/uber-eats/webhook/`  -> webhook firmado (HMAC), público,
   sin tenant en la URL: el tenant se resuelve *exclusivamente* desde el
   `uber_store_id` verificado del payload.
2. Configuración, estado de tienda y ciclo de vida de órdenes (aceptar / rechazar /
   lista / cancelar / sincronizar) para la sesión de restaurante autenticada.

Garantías de seguridad (AGENTS.md §2 y §7):

- **Ningún** endpoint de POS acepta `restaurante_id` por payload ni por query string:
  el tenant se resuelve con `get_restaurante_sesion(request)` tras
  `@restaurante_session_required`.
- Toda consulta a `Orden` filtra por `restaurante` y `canal_venta`; un id de otro
  tenant devuelve `404` **sin** realizar ninguna llamada a la API de Uber.
- `GET /config/` nunca devuelve `client_secret`, `webhook_secret` ni
  `credenciales_cifradas`: solo banderas booleanas de presencia.
- Los errores se devuelven como JSON con mensajes de dominio acotados: jamás
  tracebacks ni secretos.
"""

import json
import logging
from typing import Any, Dict, Optional, Tuple

from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from Menu.models import IntegracionUberEats, Orden
from Menu.module_gates import module_required
from Menu.services import uber_eats_service as uber_service
from Menu.services.uber_eats_client import UberEatsAPIError, UberEatsConfigError
from Menu.views import get_restaurante_sesion, restaurante_session_required

logger = logging.getLogger(__name__)

UBER_WEBHOOK_PATH = '/api/integrations/uber-eats/webhook/'
MAX_TIEMPO_PREPARACION = 180
MAX_REASON_LEN = 255

# Claves de credenciales cifradas (Fernet) que el POS puede actualizar.
CLAVES_CREDENCIALES = (
    'client_id',
    'client_secret',
    'webhook_secret',
    'order_scope',
    'store_scope',
)

# Claves de configuración deliberadamente NO aceptadas por el POS: permitir que un
# tenant fije el host de Uber abriría un SSRF y filtraría el `client_secret` a un
# servidor controlado por el atacante. Se rechazan de forma audible (400).
CLAVES_CONFIG_PROHIBIDAS = (
    'api_base_url',
    'auth_base_url',
)

# Campos operativos simples que el POS puede actualizar en la integración.
CAMPOS_BOOLEANOS_CONFIG = (
    'activa',
    'sandbox_mode',
    'auto_aceptar_ordenes',
    'sincronizar_estado_con_turno',
)


# ==============================================================================
# Helpers
# ==============================================================================
def _error(mensaje: str, code: str, status: int) -> JsonResponse:
    """Respuesta de error homogénea sin filtrar detalles internos."""
    return JsonResponse({'success': False, 'error': mensaje, 'code': code}, status=status)


def _parse_body(request: HttpRequest) -> Dict[str, Any]:
    """
    Parsea el cuerpo JSON del request.

    Devuelve `{}` si el cuerpo está vacío y `None` si el JSON es inválido.
    """
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _resolver_restaurante_sesion(request: HttpRequest):
    """Tenant de la sesión operativa. Única fuente válida para los endpoints de POS."""
    return get_restaurante_sesion(request)


def _integracion_de(restaurante) -> IntegracionUberEats:
    """Retorna la integración del restaurante, creando una inactiva si no existe."""
    integracion = IntegracionUberEats.all_objects.filter(restaurante=restaurante).first()
    if integracion is None:
        integracion = IntegracionUberEats(restaurante=restaurante)
    return integracion


def _serializar_config(integracion: IntegracionUberEats) -> Dict[str, Any]:
    """
    Serializa la configuración pública de la integración.

    NUNCA expone `client_secret`, `webhook_secret` ni `credenciales_cifradas`;
    solo banderas booleanas de presencia y datos no sensibles.
    """
    existente = bool(integracion.pk)
    # Las banderas se derivan del contenido real de las credenciales, no de la
    # existencia de la fila: una integración recién creada no tiene secretos.
    credenciales = {}
    try:
        credenciales = integracion.get_credenciales() or {}
    except Exception:  # pragma: no cover - descifrado defensivo
        logger.warning(
            'No se pudieron descifrar las credenciales Uber Eats del tenant %s.',
            getattr(integracion, 'restaurante_id', None),
            exc_info=True,
        )
        credenciales = {}

    has_client_id = bool(str(credenciales.get('client_id') or '').strip())
    has_client_secret = bool(str(credenciales.get('client_secret') or '').strip())
    has_webhook_secret = bool(str(credenciales.get('webhook_secret') or '').strip())

    return {
        'success': True,
        'uber_store_id': integracion.uber_store_id or '',
        'activa': bool(integracion.activa),
        'sandbox_mode': bool(integracion.sandbox_mode),
        'auto_aceptar_ordenes': bool(integracion.auto_aceptar_ordenes),
        'sincronizar_estado_con_turno': bool(integracion.sincronizar_estado_con_turno),
        'tiempo_preparacion_minutos': int(integracion.tiempo_preparacion_minutos or 0),
        'estado_tienda_uber': integracion.estado_tienda_uber or '',
        'pausada_hasta': integracion.pausada_hasta.isoformat() if integracion.pausada_hasta else None,
        'ultima_sincronizacion': (
            integracion.ultima_sincronizacion.isoformat()
            if integracion.ultima_sincronizacion
            else None
        ),
        'webhook_path': UBER_WEBHOOK_PATH,
        'has_client_id': has_client_id,
        'has_client_secret': has_client_secret,
        'has_webhook_secret': has_webhook_secret,
        'tiene_credenciales_propias': bool(
            getattr(integracion, 'tiene_credenciales_propias', False)
        ),
        'existe': existente,
    }


def _orden_uber_del_tenant(restaurante, orden_id) -> Optional[Orden]:
    """
    Busca una orden Uber Eats estrictamente dentro del tenant activo.

    Un id de otro restaurante (o de otro canal) no existe para este endpoint:
    se devuelve `None` y la vista responde `404` sin llamar a Uber.
    """
    return Orden.all_objects.filter(
        id=orden_id,
        restaurante=restaurante,
        canal_venta=Orden.CANAL_UBER_EATS,
    ).first()


def _resultado_orden(orden: Orden, **extra) -> JsonResponse:
    """Cuerpo de respuesta homogéneo para las acciones del ciclo de vida."""
    payload = {
        'success': True,
        'orden_id': orden.id,
        'uber_order_state': orden.uber_order_state,
        'estado': orden.estado,
        'stock_descontado': bool(orden.stock_descontado),
    }
    payload.update(extra)
    return JsonResponse(payload, status=200)


def _error_servicio(exc: Exception) -> JsonResponse:
    """
    Traduce excepciones del servicio a respuestas JSON acotadas.

    - `PermissionError` / `ValueError` -> 400 (violación de guardrail de dominio).
    - `UberEatsConfigError` -> 400 (configuración incompleta del tenant).
    - `UberEatsAPIError` -> 502 (fallo del proveedor).
    """
    if isinstance(exc, UberEatsAPIError):
        logger.warning('Fallo upstream Uber Eats: %s', exc)
        return _error('La API de Uber Eats no respondió correctamente.', 'UBER_API_ERROR', 502)
    if isinstance(exc, UberEatsConfigError):
        logger.info('Configuración Uber Eats incompleta: %s', exc)
        return _error(str(exc), 'UBER_CONFIG_ERROR', 400)
    logger.info('Operación Uber Eats rechazada: %s', exc)
    return _error(str(exc), 'UBER_INVALID_OPERATION', 400)


# ==============================================================================
# Webhook (público, firmado)
# ==============================================================================
@csrf_exempt
@require_POST
def uber_eats_webhook_api(request: HttpRequest) -> HttpResponse:
    """
    Recibe los webhooks de Uber Eats Marketplace.

    El tenant NO se toma de la URL ni del payload de forma confiable: el servicio
    valida la firma HMAC del cuerpo crudo y resuelve la tienda por `uber_store_id`.
    Uber exige un `200` con cuerpo vacío para confirmar la recepción.
    """
    firma = request.META.get('HTTP_X_UBER_SIGNATURE', '') or ''
    try:
        resultado = uber_service.procesar_webhook_uber_eats(request.body, firma)
    except Exception:
        # Ante un fallo inesperado se responde 503 para que Uber reintente.
        logger.exception('Error inesperado procesando webhook Uber Eats.')
        return HttpResponse(status=503)

    http_status = int(resultado.get('http_status', 400) or 400)
    if http_status == 200:
        return HttpResponse(status=200)
    return HttpResponse(status=http_status)


# ==============================================================================
# Configuración de la integración
# ==============================================================================
@restaurante_session_required
@module_required('delivery', json_response=True)
@require_http_methods(['GET', 'POST'])
def uber_eats_config_api(request: HttpRequest) -> JsonResponse:
    """Consulta (GET) y actualiza (POST) la configuración Uber Eats del tenant activo."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    integracion = _integracion_de(restaurante)

    if request.method == 'GET':
        return JsonResponse(_serializar_config(integracion), status=200)

    data = _parse_body(request)
    if data is None:
        return _error('El cuerpo de la petición no es JSON válido.', 'INVALID_JSON', 400)

    # SSRF (P1): las base URLs de Uber no son configurables por el tenant.
    for clave in CLAVES_CONFIG_PROHIBIDAS:
        if clave in data:
            logger.warning(
                'Intento de fijar %s por payload en el restaurante %s.',
                clave,
                restaurante.id,
            )
            return _error(
                f'{clave} no es configurable: los hosts de Uber Eats los define la plataforma.',
                'UBER_BASE_URL_NOT_ALLOWED',
                400,
            )

    # `restaurante_id` u otras claves de tenancy del payload se ignoran por completo.
    campos_actualizados = []

    if 'uber_store_id' in data:
        valor = data.get('uber_store_id')
        integracion.uber_store_id = IntegracionUberEats._normalizar_store_id(valor)
        campos_actualizados.append('uber_store_id')

    for campo in CAMPOS_BOOLEANOS_CONFIG:
        if campo not in data:
            continue
        valor = data.get(campo)
        if not isinstance(valor, bool):
            return _error(f'El campo {campo} debe ser booleano.', 'INVALID_CONFIG', 400)
        setattr(integracion, campo, valor)
        campos_actualizados.append(campo)

    if 'tiempo_preparacion_minutos' in data:
        try:
            minutos = int(data.get('tiempo_preparacion_minutos'))
        except (TypeError, ValueError):
            return _error(
                'El tiempo de preparación debe ser un entero entre 1 y 180 minutos.',
                'INVALID_PREP_TIME',
                400,
            )
        if minutos < 1 or minutos > MAX_TIEMPO_PREPARACION:
            return _error(
                'El tiempo de preparación debe estar entre 1 y 180 minutos.',
                'INVALID_PREP_TIME',
                400,
            )
        integracion.tiempo_preparacion_minutos = minutos
        campos_actualizados.append('tiempo_preparacion_minutos')

    # Credenciales cifradas: se mezclan con las existentes para no borrar secretos
    # que el cliente no envió. Un valor explícitamente vacío (`''` o `null`) sí borra.
    if any(clave in data for clave in CLAVES_CREDENCIALES):
        credenciales = dict(integracion.get_credenciales())
        for clave in CLAVES_CREDENCIALES:
            if clave not in data:
                continue
            valor = data.get(clave)
            if valor is None or (isinstance(valor, str) and not valor.strip()):
                credenciales.pop(clave, None)
            else:
                credenciales[clave] = str(valor).strip()
        integracion.set_credenciales(credenciales)
        campos_actualizados.append('credenciales_cifradas')

    try:
        integracion.full_clean()
        with transaction.atomic():
            integracion.save()
    except IntegrityError:
        # `uber_store_id` ya está tomado por OTRO tenant: no se revela cuál.
        logger.info('Intento de reutilizar un uber_store_id ya asignado por otro tenant.')
        return _error(
            'El Store ID de Uber Eats ya está registrado en otra cuenta.',
            'UBER_STORE_ID_DUPLICADO',
            409,
        )
    except Exception as exc:
        from django.core.exceptions import ValidationError

        if isinstance(exc, ValidationError):
            return _error(
                'La configuración enviada no es válida.',
                'INVALID_CONFIG',
                400,
            )
        logger.exception('Fallo guardando la configuración Uber Eats del tenant %s', restaurante.id)
        return _error('No se pudo guardar la configuración.', 'CONFIG_SAVE_FAILED', 500)

    return JsonResponse(_serializar_config(integracion), status=200)


# ==============================================================================
# Estado de tienda
# ==============================================================================
@restaurante_session_required
@module_required('delivery', json_response=True)
@require_http_methods(['GET', 'POST'])
def uber_eats_store_status_api(request: HttpRequest) -> JsonResponse:
    """Consulta (GET) y empuja (POST) el estado online/offline de la tienda en Uber."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    if request.method == 'GET':
        if request.GET.get('local') in ('1', 'true', 'True'):
            integracion = IntegracionUberEats.all_objects.filter(restaurante=restaurante).first()
            if integracion is None:
                return JsonResponse({
                    'success': True,
                    'source': 'cache',
                    'estado_tienda_uber': '',
                    'pausada_hasta': None,
                    'ultima_sincronizacion': None,
                    'ultimo_error': '',
                    'existe': False,
                }, status=200)
            return JsonResponse({
                'success': True,
                'source': 'cache',
                'estado_tienda_uber': integracion.estado_tienda_uber or '',
                'pausada_hasta': integracion.pausada_hasta.isoformat() if integracion.pausada_hasta else None,
                'ultima_sincronizacion': (
                    integracion.ultima_sincronizacion.isoformat()
                    if integracion.ultima_sincronizacion
                    else None
                ),
                'ultimo_error': integracion.ultimo_error or '',
                'existe': True,
            }, status=200)

        try:
            resultado = uber_service.obtener_estado_tienda_uber(restaurante)
        except UberEatsConfigError as exc:
            return _error(str(exc), 'UBER_CONFIG_ERROR', 400)
        except UberEatsAPIError:
            logger.warning('Fallo consultando estado de tienda Uber Eats.')
            return _error('La API de Uber Eats no respondió correctamente.', 'UBER_API_ERROR', 502)

        if not resultado.get('ok'):
            return _error(
                resultado.get('detail') or 'No se pudo consultar el estado de la tienda.',
                'UBER_CONFIG_ERROR',
                400,
            )
        return JsonResponse({
            'success': True,
            'source': 'uber',
            'status': resultado.get('status', ''),
        }, status=200)

    data = _parse_body(request)
    if data is None:
        return _error('El cuerpo de la petición no es JSON válido.', 'INVALID_JSON', 400)

    status = data.get('status')
    if not isinstance(status, str) or status.strip().upper() not in uber_service.UBER_ESTADO_TIENDA_VALIDOS:
        return _error(
            "El estado debe ser 'ONLINE' u 'OFFLINE'.",
            'INVALID_STATUS',
            400,
        )

    try:
        resultado = uber_service.actualizar_estado_tienda_uber(
            restaurante,
            status,
            reason=str(data.get('reason') or '')[:MAX_REASON_LEN],
            is_offline_until=data.get('is_offline_until'),
        )
    except UberEatsConfigError as exc:
        return _error(str(exc), 'UBER_CONFIG_ERROR', 400)
    except UberEatsAPIError:
        logger.warning('Fallo actualizando estado de tienda Uber Eats.')
        return _error('La API de Uber Eats no respondió correctamente.', 'UBER_API_ERROR', 502)
    except ValueError as exc:
        return _error(str(exc), 'INVALID_STATUS', 400)

    if not resultado.get('ok'):
        return _error(
            resultado.get('detail') or 'No se pudo actualizar el estado de la tienda.',
            'UBER_CONFIG_ERROR',
            400,
        )
    return JsonResponse({
        'success': True,
        'status': resultado.get('status', ''),
        'estado_tienda_uber': resultado.get('status', ''),
    }, status=200)


# ==============================================================================
# Ciclo de vida de órdenes
# ==============================================================================
@restaurante_session_required
@module_required('delivery', json_response=True)
@require_POST
def uber_eats_order_accept_api(request: HttpRequest, orden_id: int) -> JsonResponse:
    """Acepta una orden Uber Eats del tenant activo y descuenta inventario."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    orden = _orden_uber_del_tenant(restaurante, orden_id)
    if orden is None:
        return _error('Orden no encontrada.', 'ORDEN_NOT_FOUND', 404)

    data = _parse_body(request)
    if data is None:
        return _error('El cuerpo de la petición no es JSON válido.', 'INVALID_JSON', 400)

    prep_minutes = data.get('prep_minutes')
    if prep_minutes in (None, ''):
        prep_minutes = None
    else:
        try:
            prep_minutes = int(prep_minutes)
        except (TypeError, ValueError):
            return _error('prep_minutes debe ser un entero.', 'INVALID_PREP_TIME', 400)

    try:
        orden_actualizada = uber_service.aceptar_orden_uber(
            orden,
            restaurante,
            accepted_by=str(data.get('accepted_by') or '')[:120],
            prep_minutes=prep_minutes,
            pickup_instructions=data.get('pickup_instructions') or None,
        )
    except (UberEatsAPIError, UberEatsConfigError, PermissionError, ValueError) as exc:
        return _error_servicio(exc)

    return _resultado_orden(
        orden_actualizada,
        uber_order_state=orden_actualizada.uber_order_state,
    )


@restaurante_session_required
@module_required('delivery', json_response=True)
@require_POST
def uber_eats_order_deny_api(request: HttpRequest, orden_id: int) -> JsonResponse:
    """Rechaza una orden Uber Eats del tenant activo."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    orden = _orden_uber_del_tenant(restaurante, orden_id)
    if orden is None:
        return _error('Orden no encontrada.', 'ORDEN_NOT_FOUND', 404)

    data = _parse_body(request)
    if data is None:
        return _error('El cuerpo de la petición no es JSON válido.', 'INVALID_JSON', 400)

    try:
        orden_actualizada = uber_service.rechazar_orden_uber(
            orden,
            restaurante,
            reason_type=str(data.get('reason_type') or 'OTHER')[:64],
            info=str(data.get('info') or '')[:MAX_REASON_LEN],
            client_error_code=data.get('client_error_code'),
        )
    except (UberEatsAPIError, UberEatsConfigError, PermissionError, ValueError) as exc:
        return _error_servicio(exc)

    return _resultado_orden(orden_actualizada)


@restaurante_session_required
@module_required('delivery', json_response=True)
@require_POST
def uber_eats_order_ready_api(request: HttpRequest, orden_id: int) -> JsonResponse:
    """Marca una orden Uber Eats como lista para retiro."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    orden = _orden_uber_del_tenant(restaurante, orden_id)
    if orden is None:
        return _error('Orden no encontrada.', 'ORDEN_NOT_FOUND', 404)

    try:
        orden_actualizada = uber_service.marcar_lista_orden_uber(orden, restaurante)
    except (UberEatsAPIError, UberEatsConfigError, PermissionError, ValueError) as exc:
        return _error_servicio(exc)

    return _resultado_orden(orden_actualizada)


@restaurante_session_required
@module_required('delivery', json_response=True)
@require_POST
def uber_eats_order_cancel_api(request: HttpRequest, orden_id: int) -> JsonResponse:
    """Cancela una orden Uber Eats del tenant activo."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    orden = _orden_uber_del_tenant(restaurante, orden_id)
    if orden is None:
        return _error('Orden no encontrada.', 'ORDEN_NOT_FOUND', 404)

    data = _parse_body(request)
    if data is None:
        return _error('El cuerpo de la petición no es JSON válido.', 'INVALID_JSON', 400)

    try:
        orden_actualizada = uber_service.cancelar_orden_uber(
            orden,
            restaurante,
            reason_type=str(data.get('reason_type') or 'OTHER')[:64],
            info=str(data.get('info') or '')[:MAX_REASON_LEN],
            client_error_code=data.get('client_error_code'),
        )
    except (UberEatsAPIError, UberEatsConfigError, PermissionError, ValueError) as exc:
        return _error_servicio(exc)

    return _resultado_orden(orden_actualizada)


@restaurante_session_required
@module_required('delivery', json_response=True)
@require_POST
def uber_eats_orders_sync_api(request: HttpRequest) -> JsonResponse:
    """Polling de recuperación: ingesta las órdenes Uber Eats pendientes del tenant."""
    restaurante = _resolver_restaurante_sesion(request)
    if restaurante is None:
        return _error('No hay una sesión de restaurante activa.', 'RESTAURANT_SESSION_REQUIRED', 401)

    try:
        resumen = uber_service.sincronizar_ordenes_uber(restaurante)
    except UberEatsConfigError as exc:
        return _error(str(exc), 'UBER_CONFIG_ERROR', 400)

    payload = {'success': True}
    payload.update(resumen if isinstance(resumen, dict) else {})
    return JsonResponse(payload, status=200)
