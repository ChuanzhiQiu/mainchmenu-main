"""
Servicio de dominio para la integración Uber Eats Marketplace (Fase 3 del MVP).

Centraliza toda la lógica de negocio entre la red de Uber y el modelo de datos del
POS: procesamiento de webhooks firmados, ingesta de órdenes, ciclo de vida
(aceptar / rechazar / lista / cancelar), descuento de inventario, recuperación por
polling y sincronización online/offline de la tienda con el turno de caja.

Garantías de diseño:

1. **Multi-tenancy estricto (AGENTS.md §2)**: el tenant se resuelve *exclusivamente*
   desde el `uber_store_id` verificado del webhook (o desde la `IntegracionUberEats`
   del restaurante autenticado). Dentro del bloque de trabajo se activa el
   `set_current_restaurante()` y se restaura el contexto anterior en un `finally`.
   Las entidades relacionadas se validan por `restaurante_id` antes de tocarlas.
2. **Reglas POS (AGENTS.md §3)**: nunca se crea una `Orden` sin un `TurnoCaja`
   abierto en el mismo restaurante. Si no hay turno, la orden se rechaza en Uber
   con motivo `STORE_CLOSED` y no se persiste ninguna orden huérfana.
3. **Disciplina monetaria (AGENTS.md §4)**: ningún monto pasa por `float`. Todos
   los `amount_e5` se convierten con `amount_e5_to_decimal` a `Decimal` con 2
   decimales.
"""

import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, Optional, Tuple

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from Menu.models import (
    IntegracionUberEats,
    Orden,
    OrdenItem,
    Plato,
    PlatoPrecioCanal,
    TurnoCaja,
    UberEatsWebhookEvent,
)
from Menu.services.inventory_service import descontar_stock_orden
from Menu.services.uber_eats_client import (
    UBER_STORE_STATUSES,
    UberEatsAPIError,
    UberEatsClient,
    UberEatsConfigError,
    amount_e5_to_decimal,
    verify_webhook_signature,
)
from Menu.tenant_context import reset_current_tenant, set_current_tenant

logger = logging.getLogger(__name__)

CERO = Decimal('0.00')
_CENTAVOS = Decimal('0.01')
MAX_DETALLES_ENTREGA = 255
MAX_NOMBRE_CLIENTE = 60
MAX_DISPLAY_ID = 32
MAX_ERROR_LEN = 2000

EVENT_ORDER_NOTIFICATION = 'orders.notification'
EVENT_ORDER_SCHEDULED_NOTIFICATION = 'orders.scheduled.notification'
EVENT_ORDER_CANCEL = 'orders.cancel'
EVENT_ORDER_FAILURE = 'orders.failure'
EVENT_STORE_STATUS_CHANGED = 'store.status.changed'

UBER_ESTADO_TIENDA_VALIDOS = tuple(sorted(UBER_STORE_STATUSES))

ESTADOS_WEBHOOK_TERMINALES = (
    UberEatsWebhookEvent.ESTADO_PROCESADO,
    UberEatsWebhookEvent.ESTADO_IGNORADO,
)

# Motivo por defecto de cobro para órdenes del marketplace: Uber liquida al local
# fuera del POS, por lo que la rendición se registra como transferencia.
TIPO_PAGO_UBER = 'Transferencia'

# `Orden.tipo_servicio` es un CharField libre; la convención del proyecto es
# 'mostrador' | 'salon' | 'delivery'.
TIPO_SERVICIO_DELIVERY = 'delivery'


# ==============================================================================
# Helpers internos
# ==============================================================================
def _resultado(
    http_status: int,
    action: str,
    event_id: str = '',
    orden_id: Optional[int] = None,
    detail: str = '',
) -> Dict[str, Any]:
    """Construye el diccionario de retorno homogéneo de `procesar_webhook_uber_eats`."""
    return {
        'http_status': int(http_status),
        'action': str(action),
        'event_id': event_id or '',
        'orden_id': orden_id,
        'detail': detail or '',
    }


def _truncar(valor: Any, limite: int) -> str:
    """Convierte a texto recortado, respetando el largo máximo de los campos CharField."""
    if valor is None:
        return ''
    texto = str(valor).strip()
    return texto[:limite]


def _registrar_error(integracion: Optional[IntegracionUberEats], mensaje: str) -> None:
    """Persiste el último error operativo de la integración sin propagar excepciones."""
    if integracion is None or not integracion.pk:
        return
    texto = _truncar(mensaje, MAX_ERROR_LEN)
    integracion.ultimo_error = texto
    try:
        integracion.save(update_fields=['ultimo_error', 'actualizado_en'])
    except Exception:  # pragma: no cover - persistencia defensiva
        logger.warning('No se pudo guardar ultimo_error de la integración Uber Eats.', exc_info=True)


def _marcar_sincronizacion(
    integracion: Optional[IntegracionUberEats],
    campos_extra: Tuple[str, ...] = (),
) -> None:
    """
    Actualiza `ultima_sincronizacion` de la integración (best-effort).

    `campos_extra` permite persistir en el mismo UPDATE otros campos que el
    llamador ya mutó en memoria (por ejemplo `estado_tienda_uber`).
    """
    if integracion is None or not integracion.pk:
        return
    integracion.ultima_sincronizacion = timezone.now()
    update_fields = ['ultima_sincronizacion', 'actualizado_en']
    for campo in campos_extra:
        if campo not in update_fields:
            update_fields.append(campo)
    try:
        integracion.save(update_fields=update_fields)
    except Exception:  # pragma: no cover - persistencia defensiva
        logger.warning('No se pudo actualizar ultima_sincronizacion de Uber Eats.', exc_info=True)


def _get_integracion(restaurante) -> Optional[IntegracionUberEats]:
    """Recupera la integración del restaurante sin depender del contexto activo."""
    if restaurante is None:
        return None
    return (
        IntegracionUberEats.all_objects.select_related('restaurante')
        .filter(restaurante_id=getattr(restaurante, 'id', restaurante))
        .first()
    )


def _resolver_cliente(integracion: IntegracionUberEats, client: Any = None) -> Any:
    """Reutiliza el cliente inyectado o construye uno nuevo desde la integración."""
    if client is not None:
        return client
    return UberEatsClient.for_integracion(integracion)


def _secretos_webhook(integracion: Optional[IntegracionUberEats]) -> Iterable[str]:
    """Devuelve los secretos candidatos (Fernet del tenant) para validar el HMAC."""
    candidatos = []
    if integracion is None:
        return candidatos
    try:
        credenciales = integracion.get_credenciales() or {}
    except Exception:  # pragma: no cover - descifrado defensivo
        logger.warning('No se pudieron descifrar credenciales Uber Eats para el HMAC.', exc_info=True)
        return candidatos
    for clave in ('webhook_secret', 'client_secret'):
        valor = credenciales.get(clave)
        if valor and str(valor).strip():
            candidatos.append(str(valor).strip())
    return candidatos


def _verificar_firma(raw_body: bytes, signature_header: str) -> bool:
    """
    Valida la firma HMAC del webhook.

    Primero intenta con el secreto global (`UBER_EATS_WEBHOOK_SECRET` y
    `UBER_EATS_CLIENT_SECRET`). Si el secreto global está vacío o no coincide,
    cae de forma deliberada al secreto Fernet del tenant (precedencia por el
    `meta.user_id` del cuerpo), sin confiar en ningún otro dato del payload.
    """
    if not signature_header:
        return False

    secretos_globales = [
        getattr(settings, 'UBER_EATS_WEBHOOK_SECRET', '') or '',
        getattr(settings, 'UBER_EATS_CLIENT_SECRET', '') or '',
    ]
    for secreto in secretos_globales:
        if secreto and verify_webhook_signature(raw_body, signature_header, secreto):
            return True

    store_id = _extraer_store_id_sin_confiar(raw_body)
    if not store_id:
        return False

    integracion = (
        IntegracionUberEats.all_objects.select_related('restaurante')
        .filter(uber_store_id=store_id, activa=True)
        .first()
    )
    for secreto in _secretos_webhook(integracion):
        if verify_webhook_signature(raw_body, signature_header, secreto):
            return True
    return False


def _extraer_store_id_sin_confiar(raw_body: bytes) -> str:
    """
    Extrae `meta.user_id` del cuerpo sin haber validado la firma.

    Solo se usa para *elegir el secreto candidato*: ningún dato del payload se
    persiste ni se usa como tenant antes de que el HMAC valide.
    """
    try:
        if isinstance(raw_body, bytes):
            raw_body = raw_body.decode('utf-8')
        payload = json.loads(raw_body)
    except (ValueError, TypeError, UnicodeDecodeError):
        return ''
    if not isinstance(payload, dict):
        return ''
    meta = payload.get('meta') or {}
    if not isinstance(meta, dict):
        return ''
    return _truncar(meta.get('user_id') or meta.get('store_id'), 128)


def _cantidad_item(item: Dict[str, Any]) -> int:
    """Normaliza la cantidad de un ítem (dict `quantity.amount` o entero legacy)."""
    cantidad = item.get('quantity', 1)
    if isinstance(cantidad, dict):
        cantidad = cantidad.get('amount', 1)
    try:
        valor = int(str(cantidad).strip())
    except (TypeError, ValueError):
        return 1
    return max(valor, 1)


def _iterar_items(order_data: Dict[str, Any]) -> Iterable[Tuple[Dict[str, Any], str]]:
    """
    Itera los ítems de la orden soportando el contrato Order Fulfillment 1.0.0
    (`carts[].items[]` anidado por carrito) y el legacy `cart.items[]`.
    """
    carts = order_data.get('carts')
    if isinstance(carts, list):
        for cart in carts:
            if not isinstance(cart, dict):
                continue
            cart_id = _truncar(cart.get('id'), 128)
            for item in cart.get('items') or []:
                if isinstance(item, dict):
                    yield item, cart_id

    legacy_cart = order_data.get('cart')
    if isinstance(legacy_cart, dict):
        for item in legacy_cart.get('items') or []:
            if isinstance(item, dict):
                yield item, ''


def _indice_precios(payment: Dict[str, Any]) -> Dict[str, Decimal]:
    """
    Indexa `payment.payment_detail.price_breakdown[]` por `cart_item_id`.

    Uber entrega el monto bruto (con recargos y modificadores) en `amount_e5`;
    el neto queda como respaldo. Todo se cuantiza a 2 decimales.
    """
    indice: Dict[str, Decimal] = {}
    if not isinstance(payment, dict):
        return indice
    detalle = payment.get('payment_detail') or {}
    if not isinstance(detalle, dict):
        return indice
    for entrada in detalle.get('price_breakdown') or []:
        if not isinstance(entrada, dict):
            continue
        cart_item_id = _truncar(entrada.get('cart_item_id'), 128)
        if not cart_item_id:
            continue
        bruto = entrada.get('gross')
        neto = entrada.get('net')
        for bloque in (bruto, neto):
            if not isinstance(bloque, dict):
                continue
            valor = bloque.get('amount_e5')
            if valor in (None, ''):
                continue
            try:
                indice[cart_item_id] = amount_e5_to_decimal(valor)
            except ValueError:
                logger.warning('amount_e5 inválido en price_breakdown: %r', valor)
            break
    return indice


def _precio_legacy(item: Dict[str, Any]) -> Optional[Decimal]:
    """Extrae `item.price.unit_price.amount` del contrato legacy si está presente."""
    precio = item.get('price') or {}
    if not isinstance(precio, dict):
        return None
    unitario = precio.get('unit_price') or {}
    if not isinstance(unitario, dict):
        return None
    monto = unitario.get('amount')
    if monto in (None, ''):
        return None
    try:
        return Decimal(str(monto)).quantize(_CENTAVOS)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _resolver_plato(
    restaurante,
    external_data: str,
    item_id: str,
    titulo: str,
) -> Tuple[Optional[Plato], Optional[Decimal], str]:
    """
    Resuelve el `Plato` del POS para un ítem de Uber, siempre dentro del tenant.

    1. `PlatoPrecioCanal` con `sku_externo == external_data` (mapeo explícito).
    2. `external_data`/`item.id` numérico como `Plato.id`.
    3. Nombre exacto (case-insensitive).

    Retorna `(plato, precio_canal, sku)`.
    """
    if external_data:
        mapeo = (
            PlatoPrecioCanal.objects.select_related('plato')
            .filter(
                restaurante=restaurante,
                canal=Orden.CANAL_UBER_EATS,
                sku_externo=external_data,
            )
            .first()
        )
        if mapeo is None:
            # Algunas cuentas configuran el SKU del canal sin declarar el canal
            # explícito en la fila; se busca por restaurante sin salir del tenant.
            mapeo = (
                PlatoPrecioCanal.objects.select_related('plato')
                .filter(restaurante=restaurante, sku_externo=external_data)
                .first()
            )
        if mapeo and mapeo.plato and mapeo.plato.restaurante_id == restaurante.id:
            return mapeo.plato, mapeo.precio, external_data

    for candidato in (external_data, item_id):
        texto = str(candidato or '').strip()
        if not texto.isdigit():
            continue
        plato = Plato.objects.filter(restaurante=restaurante, id=int(texto)).first()
        if plato:
            return plato, None, texto

    if titulo:
        plato = Plato.objects.filter(
            restaurante=restaurante, nombre__iexact=titulo
        ).first()
        if plato:
            return plato, None, ''

    return None, None, ''


def _describir_modificadores(item: Dict[str, Any]) -> list:
    """Aplana `selected_modifier_groups` en una lista de strings legibles."""
    grupos = []
    for grupo in item.get('selected_modifier_groups') or []:
        if not isinstance(grupo, dict):
            continue
        titulo = _truncar(grupo.get('title') or grupo.get('name'), 80)
        seleccionados = []
        for mod in grupo.get('selected_items') or grupo.get('items') or []:
            if not isinstance(mod, dict):
                continue
            nombre = _truncar(mod.get('title') or mod.get('name'), 80)
            if nombre:
                seleccionados.append(nombre)
        if titulo or seleccionados:
            grupos.append({'grupo': titulo, 'opciones': seleccionados})
    return grupos


def _nombre_cliente(order_data: Dict[str, Any]) -> str:
    """Resuelve el nombre visible del cliente con fallback al contrato legacy."""
    clientes = order_data.get('customers')
    if isinstance(clientes, list):
        for cliente in clientes:
            if not isinstance(cliente, dict):
                continue
            nombre = cliente.get('name') or {}
            if isinstance(nombre, dict):
                display = nombre.get('display_name')
                if display:
                    return _truncar(display, MAX_NOMBRE_CLIENTE)
                partes = [nombre.get('first_name'), nombre.get('last_name')]
                unido = ' '.join(p for p in partes if p)
                if unido.strip():
                    return _truncar(unido, MAX_NOMBRE_CLIENTE)

    legacy = order_data.get('eater')
    if isinstance(legacy, dict):
        nombre = legacy.get('name') or {}
        if isinstance(nombre, dict):
            display = nombre.get('display_name')
            if display:
                return _truncar(display, MAX_NOMBRE_CLIENTE)
        if legacy.get('first_name') or legacy.get('last_name'):
            unido = ' '.join(
                p for p in (legacy.get('first_name'), legacy.get('last_name')) if p
            )
            return _truncar(unido, MAX_NOMBRE_CLIENTE)

    return 'Cliente Uber Eats'


def _validar_orden_uber(orden: Any, restaurante) -> Orden:
    """
    Guardrail de tenancy y de canal para operaciones de ciclo de vida.

    Lanza `ValueError` si el objeto recibido no es una orden de Uber Eats o si
    pertenece a otro restaurante (contaminación cross-tenant) y `PermissionError`
    si no hay `order_id_externo` para reportar a Uber.
    """
    if not isinstance(orden, Orden) or not orden.pk:
        raise ValueError('Se requiere una Orden persistida para operar contra Uber Eats.')

    tenant_esperado = getattr(restaurante, 'id', restaurante)
    if tenant_esperado is None:
        raise ValueError('Se requiere el restaurante en contexto para operar la orden.')
    if orden.restaurante_id != tenant_esperado:
        raise PermissionError(
            f'Contaminación cross-tenant: la orden #{orden.pk} pertenece al '
            f'restaurante {orden.restaurante_id}, no al restaurante {tenant_esperado}.'
        )
    if orden.canal_venta != Orden.CANAL_UBER_EATS:
        raise ValueError(
            f'La orden #{orden.pk} no es del canal Uber Eats (canal={orden.canal_venta}).'
        )
    if not orden.order_id_externo:
        raise PermissionError(
            f'La orden #{orden.pk} no tiene order_id_externo para reportar a Uber Eats.'
        )
    return orden


def _guardar_estado_orden(orden: Orden, campos: Iterable[str]) -> Orden:
    """Persiste un cambio de estado sin recalcular el total (precios ya congelados)."""
    orden._skip_total_recalc = True
    orden.save(update_fields=list(campos))
    return orden


# ==============================================================================
# Ingesta de órdenes
# ==============================================================================
def ingestar_orden_uber_eats(
    integracion: IntegracionUberEats,
    order_payload: Dict[str, Any],
    client: Any = None,
) -> Tuple[bool, Optional[Orden], str, bool]:
    """
    Convierte un payload de orden de Uber Eats en una `Orden` local.

    Retorna `(ok, orden, mensaje, repetido)`. Es idempotente por
    `(restaurante, canal_venta, order_id_externo)`.
    """
    if integracion is None:
        return False, None, 'Integración Uber Eats no configurada.', False
    if not isinstance(order_payload, dict):
        return False, None, 'Payload de orden inválido.', False

    restaurante = integracion.restaurante
    if restaurante is None:
        return False, None, 'La integración no tiene restaurante asociado.', False

    anidada = order_payload.get('order')
    order_data = anidada if isinstance(anidada, dict) else order_payload

    uber_order_id = _truncar(order_data.get('id'), 100)
    if not uber_order_id:
        return False, None, 'El payload de Uber Eats no incluye el id de la orden.', False

    store_payload = order_data.get('store')
    if isinstance(store_payload, dict):
        store_id_payload = _truncar(store_payload.get('id'), 128)
        store_id_propio = _truncar(integracion.uber_store_id, 128)
        if store_id_payload and store_id_propio and store_id_payload != store_id_propio:
            mensaje = (
                f'Orden {uber_order_id} pertenece a la tienda {store_id_payload}, '
                f'distinta de la tienda configurada {store_id_propio}.'
            )
            _registrar_error(integracion, mensaje)
            return False, None, mensaje, False

    existente = (
        Orden.objects.select_related('turno')
        .filter(
            restaurante=restaurante,
            canal_venta=Orden.CANAL_UBER_EATS,
            order_id_externo=uber_order_id,
        )
        .first()
    )
    if existente is not None:
        return True, existente, 'Orden Uber Eats ya registrada', True

    # ------------------------------------------------------------------
    # Regla POS: no se puede operar sin un turno de caja abierto.
    # ------------------------------------------------------------------
    turno_abierto = (
        TurnoCaja.objects.filter(
            restaurante=restaurante, estado=TurnoCaja.ESTADO_ABIERTO
        )
        .select_related('cajero')
        .order_by('-fecha_apertura')
        .first()
    )
    if turno_abierto is None:
        motivo = 'Sin turno de caja abierto en POS'
        try:
            cliente_uber = _resolver_cliente(integracion, client)
            cliente_uber.deny_order(
                uber_order_id, reason_type='STORE_CLOSED', info=motivo
            )
        except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
            logger.warning(
                'No se pudo rechazar en Uber la orden %s sin turno abierto: %s',
                uber_order_id,
                exc,
            )
            _registrar_error(integracion, f'{motivo}. Uber: {exc}')
        else:
            _registrar_error(integracion, motivo)
        return False, None, 'Sin turno de caja abierto; orden rechazada en Uber Eats', False

    # ------------------------------------------------------------------
    # Parseo del payload
    # ------------------------------------------------------------------
    display_id = _truncar(
        order_data.get('display_id') or uber_order_id[-5:], MAX_DISPLAY_ID
    )
    nombre_cliente = _nombre_cliente(order_data)
    precios_uber = _indice_precios(order_data.get('payment') or {})

    items_normalizados = []
    detalle_partes = []
    items_sin_match = []

    for item, cart_id in _iterar_items(order_data):
        titulo = _truncar(item.get('title') or item.get('name'), 120)
        external_data = _truncar(
            (item.get('external_data') or item.get('sku') or ''), 100
        )
        item_id = _truncar(item.get('id'), 128)
        cantidad = _cantidad_item(item)

        plato, precio_canal, sku = _resolver_plato(
            restaurante, external_data, item_id, titulo
        )

        precio_unitario = None
        for clave in (item_id, cart_id):
            if clave and clave in precios_uber:
                precio_unitario = (precios_uber[clave] / Decimal(cantidad)).quantize(
                    _CENTAVOS
                )
                break
        if precio_unitario is None:
            precio_unitario = _precio_legacy(item)
        if precio_unitario is None and precio_canal is not None:
            precio_unitario = Decimal(str(precio_canal)).quantize(_CENTAVOS)
        if precio_unitario is None and plato is not None:
            precio_unitario = Decimal(str(plato.valor)).quantize(_CENTAVOS)
        if precio_unitario is None:
            precio_unitario = CERO

        modificadores = _describir_modificadores(item)
        peticion_cliente = item.get('customer_request')
        instrucciones = _truncar(
            peticion_cliente.get('special_instructions')
            if isinstance(peticion_cliente, dict)
            else '',
            200,
        )

        items_normalizados.append(
            {
                'plato': plato,
                'cantidad': cantidad,
                'precio_unitario': precio_unitario,
                'titulo': titulo,
                'sku': sku or external_data,
                'external_data': external_data,
                'item_id': item_id,
                'modificadores': modificadores,
                'instrucciones': instrucciones,
            }
        )

        if plato is None and titulo:
            items_sin_match.append(titulo)

        etiqueta = f"{cantidad}x {titulo or sku or 'Item Uber'}"
        if modificadores:
            opciones = [
                f"{g['grupo']}: {', '.join(g['opciones'])}".strip(': ')
                for g in modificadores
                if g.get('opciones')
            ]
            if opciones:
                etiqueta += f" ({'; '.join(opciones)})"
        if instrucciones:
            etiqueta += f" [{instrucciones}]"
        detalle_partes.append(etiqueta)

    total_calculado = sum(
        (Decimal(item['precio_unitario']) * item['cantidad'] for item in items_normalizados),
        CERO,
    ).quantize(_CENTAVOS)

    uber_metadata = {
        'uber_order_id': uber_order_id,
        'display_id': display_id,
        'state': _truncar(order_data.get('state'), 32),
        'store_id': _truncar(integracion.uber_store_id, 128),
        'items': [
            {
                'item_id': item['item_id'],
                'sku': item['sku'],
                'external_data': item['external_data'],
                'titulo': item['titulo'],
                'cantidad': item['cantidad'],
                'precio_unitario': str(item['precio_unitario']),
                'plato_id': item['plato'].id if item['plato'] else None,
                'modificadores': item['modificadores'],
                'instrucciones': item['instrucciones'],
            }
            for item in items_normalizados
        ],
        'items_sin_match': items_sin_match,
        'total_calculado': str(total_calculado),
        'ingresado_en': timezone.now().isoformat(),
    }

    detalles_entrega = _truncar(' | '.join(detalle_partes), MAX_DETALLES_ENTREGA)

    # ------------------------------------------------------------------
    # Persistencia atómica
    # ------------------------------------------------------------------
    try:
        with transaction.atomic():
            orden = Orden(
                restaurante=restaurante,
                cliente=nombre_cliente or 'Cliente Uber Eats',
                canal_venta=Orden.CANAL_UBER_EATS,
                tipo_servicio=TIPO_SERVICIO_DELIVERY,
                tipo_pago=TIPO_PAGO_UBER,
                turno=turno_abierto,
                cajero=turno_abierto.cajero if turno_abierto.cajero_id else None,
                order_id_externo=uber_order_id,
                uber_display_id=display_id,
                uber_order_state=Orden.UBER_STATE_OFFERED,
                detalles_entrega=detalles_entrega,
                uber_metadata=uber_metadata,
                monto_total=total_calculado,
            )
            orden._skip_total_recalc = True
            orden.save()

            OrdenItem.objects.bulk_create(
                [
                    OrdenItem(
                        restaurante=restaurante,
                        orden=orden,
                        plato=item['plato'],
                        cantidad=item['cantidad'],
                        precio_unitario=item['precio_unitario'],
                    )
                    for item in items_normalizados
                ]
            )
    except IntegrityError:
        existente = (
            Orden.objects.filter(
                restaurante=restaurante,
                canal_venta=Orden.CANAL_UBER_EATS,
                order_id_externo=uber_order_id,
            )
            .first()
        )
        if existente is not None:
            return True, existente, 'Orden Uber Eats ya registrada', True
        logger.exception('IntegrityError al persistir la orden Uber %s', uber_order_id)
        return False, None, 'No se pudo registrar la orden Uber Eats.', False

    # ------------------------------------------------------------------
    # Auto-aceptación (opcional por configuración del tenant)
    # ------------------------------------------------------------------
    if integracion.auto_aceptar_ordenes:
        try:
            orden = aceptar_orden_uber(
                orden,
                restaurante,
                accepted_by='POS Auto-Accept',
                client=client,
            )
        except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
            logger.warning(
                'Auto-aceptación fallida para la orden %s: %s', uber_order_id, exc
            )
            _registrar_error(integracion, f'Auto-aceptación fallida: {exc}')

    return True, orden, 'Orden Uber Eats registrada', False


# ==============================================================================
# Ciclo de vida de la orden
# ==============================================================================
def aceptar_orden_uber(
    orden: Orden,
    restaurante,
    accepted_by: str = '',
    prep_minutes: Optional[int] = None,
    pickup_instructions: Optional[str] = None,
    client: Any = None,
) -> Orden:
    """Acepta la orden en Uber, marca `ACCEPTED` y descuenta inventario."""
    orden = _validar_orden_uber(orden, restaurante)
    integracion = _get_integracion(restaurante)
    cliente_uber = _resolver_cliente(integracion, client)

    ready_for_pickup_time = None
    if prep_minutes is not None:
        try:
            minutos = int(prep_minutes)
        except (TypeError, ValueError):
            minutos = None
        if minutos is not None and minutos >= 0:
            from datetime import timedelta

            ready_for_pickup_time = timezone.now() + timedelta(minutes=minutos)

    respuesta = cliente_uber.accept_order(
        orden.order_id_externo,
        ready_for_pickup_time=ready_for_pickup_time,
        accepted_by=accepted_by or None,
        order_pickup_instructions=pickup_instructions,
    )

    orden.uber_order_state = Orden.UBER_STATE_ACCEPTED
    _guardar_estado_orden(orden, ['uber_order_state'])

    metadata = dict(orden.uber_metadata or {})
    metadata['accepted_by'] = accepted_by or ''
    if isinstance(respuesta, dict) and respuesta:
        metadata['accept_response'] = {
            k: v for k, v in respuesta.items() if isinstance(v, (str, int, bool))
        }
    orden.uber_metadata = metadata
    _guardar_estado_orden(orden, ['uber_metadata'])

    try:
        descontar_stock_orden(orden.id, restaurante_esperado=restaurante)
    except Exception:  # pragma: no cover - el inventario nunca bloquea la venta
        logger.exception(
            'No se pudo descontar stock de la orden Uber %s', orden.order_id_externo
        )

    orden.refresh_from_db(fields=['uber_order_state', 'stock_descontado', 'uber_metadata'])
    return orden


def rechazar_orden_uber(
    orden: Orden,
    restaurante,
    reason_type: str = 'OTHER',
    info: str = '',
    client_error_code: Any = None,
    client: Any = None,
) -> Orden:
    """Rechaza la orden en Uber y la deja `Eliminada` + `DENIED` localmente."""
    orden = _validar_orden_uber(orden, restaurante)
    integracion = _get_integracion(restaurante)
    cliente_uber = _resolver_cliente(integracion, client)

    cliente_uber.deny_order(
        orden.order_id_externo,
        reason_type=reason_type,
        info=info,
        client_error_code=client_error_code,
    )

    orden.estado = Orden.ESTADO_ELIMINADA
    orden.uber_order_state = Orden.UBER_STATE_DENIED
    _guardar_estado_orden(orden, ['estado', 'uber_order_state'])
    return orden


def marcar_lista_orden_uber(orden: Orden, restaurante, client: Any = None) -> Orden:
    """Marca la orden como lista para retiro en Uber y localmente (`READY`)."""
    orden = _validar_orden_uber(orden, restaurante)
    integracion = _get_integracion(restaurante)
    cliente_uber = _resolver_cliente(integracion, client)

    cliente_uber.mark_order_ready(orden.order_id_externo)

    orden.uber_order_state = Orden.UBER_STATE_READY
    _guardar_estado_orden(orden, ['uber_order_state'])
    return orden


def cancelar_orden_uber(
    orden: Orden,
    restaurante,
    reason_type: str = 'OTHER',
    info: str = '',
    client_error_code: Any = None,
    client: Any = None,
) -> Orden:
    """Cancela la orden en Uber y la deja `Eliminada` + `CANCELED` localmente."""
    orden = _validar_orden_uber(orden, restaurante)
    integracion = _get_integracion(restaurante)
    cliente_uber = _resolver_cliente(integracion, client)

    cliente_uber.cancel_order(
        orden.order_id_externo,
        reason_type=reason_type,
        info=info,
        client_error_code=client_error_code,
    )

    orden.estado = Orden.ESTADO_ELIMINADA
    orden.uber_order_state = Orden.UBER_STATE_CANCELED
    _guardar_estado_orden(orden, ['estado', 'uber_order_state'])
    return orden


# ==============================================================================
# Recuperación (polling) y estado de tienda
# ==============================================================================
def sincronizar_ordenes_uber(
    restaurante,
    states: Iterable[str] = ('OFFERED', 'ACCEPTED'),
    client: Any = None,
) -> Dict[str, Any]:
    """
    Polling de recuperación: ingesta las órdenes que pudieron perderse por webhook.

    Cada orden se procesa de forma aislada e idempotente; un fallo individual no
    aborta el lote.
    """
    resumen = {
        'created': 0,
        'existing': 0,
        'denied_or_skipped': 0,
        'errors': 0,
        'total': 0,
        'mensaje': '',
    }
    integracion = _get_integracion(restaurante)
    if integracion is None or not integracion.uber_store_id:
        resumen['mensaje'] = 'Integración Uber Eats sin store id configurado.'
        return resumen

    store_id = integracion.uber_store_id
    try:
        cliente_uber = _resolver_cliente(integracion, client)
        respuesta = cliente_uber.list_orders(
            store_id, states=states, expand='carts,payment,deliveries'
        )
    except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
        logger.warning('Fallo listando órdenes Uber de la tienda %s: %s', store_id, exc)
        _registrar_error(integracion, f'Sincronización fallida: {exc}')
        resumen['errors'] = 1
        resumen['mensaje'] = str(exc)
        return resumen

    ordenes_remotas = []
    if isinstance(respuesta, dict):
        for clave in ('orders', 'data'):
            if isinstance(respuesta.get(clave), list):
                ordenes_remotas = respuesta[clave]
                break

    for payload in ordenes_remotas:
        if not isinstance(payload, dict):
            continue
        resumen['total'] += 1
        try:
            ok, orden, mensaje, repetido = ingestar_orden_uber_eats(
                integracion, payload, client=client
            )
        except Exception:  # pragma: no cover - aislamiento de fallos del lote
            logger.exception('Fallo ingiriendo orden Uber durante la sincronización.')
            resumen['errors'] += 1
            continue

        if ok and repetido:
            resumen['existing'] += 1
        elif ok:
            resumen['created'] += 1
        elif 'turno' in mensaje.lower() or 'tienda' in mensaje.lower():
            resumen['denied_or_skipped'] += 1
        else:
            resumen['errors'] += 1

    _marcar_sincronizacion(integracion)
    return resumen


def obtener_estado_tienda_uber(restaurante, client: Any = None) -> Dict[str, Any]:
    """Consulta el estado online/offline de la tienda en Uber y lo refleja localmente."""
    integracion = _get_integracion(restaurante)
    if integracion is None or not integracion.uber_store_id:
        return {'ok': False, 'status': '', 'detail': 'Integración Uber Eats sin store id.'}

    try:
        cliente_uber = _resolver_cliente(integracion, client)
        respuesta = cliente_uber.get_store_status(integracion.uber_store_id)
    except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
        logger.warning('Fallo consultando estado de tienda Uber: %s', exc)
        _registrar_error(integracion, f'Estado de tienda: {exc}')
        return {'ok': False, 'status': '', 'detail': str(exc)}

    status = ''
    if isinstance(respuesta, dict):
        status = _truncar(
            respuesta.get('status') or respuesta.get('store_status'), 16
        ).upper()
    if status in UBER_ESTADO_TIENDA_VALIDOS:
        integracion.estado_tienda_uber = status
        _marcar_sincronizacion(integracion, campos_extra=('estado_tienda_uber',))
    return {'ok': True, 'status': status, 'detail': '', 'respuesta': respuesta}


def actualizar_estado_tienda_uber(
    restaurante,
    status: str,
    reason: str = '',
    is_offline_until: Any = None,
    client: Any = None,
) -> Dict[str, Any]:
    """Envía el estado de la tienda a Uber y lo persiste en la integración."""
    integracion = _get_integracion(restaurante)
    if integracion is None or not integracion.uber_store_id:
        return {'ok': False, 'status': '', 'detail': 'Integración Uber Eats sin store id.'}

    valor = _truncar(status, 16).upper()
    if valor not in UBER_ESTADO_TIENDA_VALIDOS:
        raise ValueError(f'status inválido para Uber Eats: {status!r}')

    try:
        cliente_uber = _resolver_cliente(integracion, client)
        respuesta = cliente_uber.set_store_status(
            integracion.uber_store_id,
            valor,
            reason=reason,
            is_offline_until=is_offline_until,
        )
    except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
        logger.warning('Fallo actualizando estado de tienda Uber a %s: %s', valor, exc)
        _registrar_error(integracion, f'Estado {valor}: {exc}')
        return {'ok': False, 'status': valor, 'detail': str(exc)}

    integracion.estado_tienda_uber = valor
    _marcar_sincronizacion(integracion, campos_extra=('estado_tienda_uber',))
    return {'ok': True, 'status': valor, 'detail': '', 'respuesta': respuesta}


def sincronizar_estado_tienda_por_turno(
    restaurante,
    turno_abierto: bool,
    reason: str = '',
    client: Any = None,
) -> Dict[str, Any]:
    """
    Hook fail-safe para apertura/cierre de turno.

    - Al abrir un turno, pone la tienda `ONLINE`.
    - Al cerrar, solo la pone `OFFLINE` si no queda **ningún otro** turno abierto
      en el restaurante.
    - Nunca propaga excepciones: los errores de Uber se registran en `ultimo_error`.
    """
    integracion = _get_integracion(restaurante)
    if integracion is None or not integracion.uber_store_id:
        return {'ok': False, 'status': '', 'detail': 'Integración Uber Eats sin store id.'}
    if not getattr(integracion, 'activa', False):
        return {'ok': False, 'status': '', 'detail': 'Integración Uber Eats inactiva.'}
    if not getattr(restaurante, 'modulo_delivery', False):
        return {'ok': False, 'status': '', 'detail': 'El restaurante no tiene delivery activo.'}
    if not getattr(integracion, 'sincronizar_estado_con_turno', False):
        return {'ok': False, 'status': '', 'detail': 'Sincronización con turno deshabilitada.'}

    if not turno_abierto:
        # Solo se apaga la tienda cuando NO queda ningún turno abierto: si el
        # hook se dispara con varios turnos en paralelo, se mantiene ONLINE.
        otro_turno = TurnoCaja.objects.filter(
            restaurante=restaurante, estado=TurnoCaja.ESTADO_ABIERTO
        ).first()
        if otro_turno is not None:
            return {
                'ok': False,
                'status': integracion.estado_tienda_uber,
                'detail': 'Otro turno sigue abierto; la tienda permanece ONLINE.',
            }

    status = 'ONLINE' if turno_abierto else 'OFFLINE'
    motivo = reason or (
        'Apertura de turno de caja' if turno_abierto else 'Cierre de turno de caja'
    )
    if integracion.estado_tienda_uber == status:
        return {
            'ok': True,
            'status': status,
            'detail': 'La tienda ya estaba en ese estado; no se llamó a Uber.',
        }

    try:
        resultado = actualizar_estado_tienda_uber(
            restaurante, status, reason=motivo, client=client
        )
    except (UberEatsAPIError, UberEatsConfigError, ValueError) as exc:
        logger.warning('Fallo sincronizando tienda con turno: %s', exc)
        _registrar_error(integracion, f'Estado por turno {status}: {exc}')
        return {'ok': False, 'status': status, 'detail': str(exc)}
    except Exception as exc:  # pragma: no cover - fail-safe absoluto para hooks
        logger.exception('Error inesperado sincronizando tienda con turno.')
        _registrar_error(integracion, f'Estado por turno {status}: {exc}')
        return {'ok': False, 'status': status, 'detail': str(exc)}

    return resultado


# ==============================================================================
# Webhooks
# ==============================================================================
def procesar_webhook_uber_eats(
    raw_body: bytes,
    signature_header: str,
    client_factory: Any = None,
) -> Dict[str, Any]:
    """
    Punto de entrada de los webhooks de Uber Eats Marketplace.

    Orden de operaciones (crítico): primero se valida la firma HMAC sobre el
    cuerpo crudo; si es inválida se responde 401 sin escribir una sola fila.
    """
    # 1. Firma antes que cualquier confianza en el payload.
    if not _verificar_firma(raw_body, signature_header):
        logger.warning('Webhook Uber Eats con firma inválida o ausente.')
        return _resultado(401, 'invalid_signature', detail='Firma HMAC inválida o ausente.')

    # 2. Parseo del JSON.
    try:
        if isinstance(raw_body, bytes):
            texto = raw_body.decode('utf-8')
        else:
            texto = raw_body
        payload = json.loads(texto)
    except (ValueError, TypeError, UnicodeDecodeError):
        return _resultado(400, 'invalid_json', detail='Cuerpo JSON inválido.')

    if not isinstance(payload, dict):
        return _resultado(400, 'invalid_json', detail='El cuerpo debe ser un objeto JSON.')

    event_id = _truncar(payload.get('event_id') or payload.get('id'), 128)
    event_type = _truncar(payload.get('event_type') or payload.get('type'), 64)
    resource_href = payload.get('resource_href') or ''
    meta = payload.get('meta') if isinstance(payload.get('meta'), dict) else {}
    store_id = _truncar(meta.get('user_id') or meta.get('store_id'), 128)
    order_id = _truncar(meta.get('resource_id'), 128)

    if not event_id:
        return _resultado(400, 'invalid_payload', detail='Falta event_id en el webhook.')

    integracion = (
        IntegracionUberEats.all_objects.select_related('restaurante')
        .filter(uber_store_id=store_id)
        .first()
    )
    if (
        integracion is None
        or not integracion.activa
        or integracion.restaurante is None
        or not integracion.restaurante.activo
        or not integracion.restaurante.modulo_delivery
    ):
        logger.info('Webhook Uber Eats ignorado: tienda %s inactiva o inexistente.', store_id)
        return _resultado(
            200,
            'ignored_inactive_store',
            event_id=event_id,
            detail=f'Tienda {store_id or "(sin store id)"} inactiva o no registrada.',
        )

    restaurante = integracion.restaurante
    token = set_current_tenant(restaurante)
    try:
        return _procesar_webhook_con_tenant(
            integracion=integracion,
            restaurante=restaurante,
            payload=payload,
            event_id=event_id,
            event_type=event_type,
            store_id=store_id,
            order_id=order_id,
            resource_href=resource_href,
            client_factory=client_factory,
        )
    finally:
        # Restaura el tenant previo (p. ej. el del request o el de un test).
        reset_current_tenant(token)


def _procesar_webhook_con_tenant(
    integracion: IntegracionUberEats,
    restaurante,
    payload: Dict[str, Any],
    event_id: str,
    event_type: str,
    store_id: str,
    order_id: str,
    resource_href: Any,
    client_factory: Any,
) -> Dict[str, Any]:
    """Cuerpo del procesamiento de webhooks, ya dentro del contexto del tenant."""
    evento, creado = _reclamar_evento(
        restaurante=restaurante,
        event_id=event_id,
        event_type=event_type,
        resource_id=order_id,
        uber_store_id=store_id,
        payload=payload,
    )
    if evento.restaurante_id != restaurante.id:
        # Aislamiento de tenancy: un `event_id` ya reclamado por otro restaurante
        # es intocable. No se sobrescribe su estado, no se crea orden local y no
        # se llama a Uber; se audita el intento y se responde 200 para no filtrar
        # la existencia del evento ajeno.
        logger.warning(
            'Webhook Uber Eats %s reclamado por el restaurante %s pero recibido '
            'para el restaurante %s: evento ignorado.',
            event_id,
            evento.restaurante_id,
            restaurante.id,
        )
        return _resultado(
            200,
            'cross_tenant_event_conflict',
            event_id=event_id,
            detail='event_id pertenece a otro restaurante',
        )

    if not creado and evento.estado in ESTADOS_WEBHOOK_TERMINALES:
        return _resultado(
            200,
            'duplicate_event',
            event_id=event_id,
            detail=f'Evento ya procesado con estado {evento.estado}.',
        )

    try:
        if event_type in (EVENT_ORDER_NOTIFICATION, EVENT_ORDER_SCHEDULED_NOTIFICATION):
            return _manejar_notificacion_orden(
                integracion=integracion,
                restaurante=restaurante,
                evento=evento,
                event_id=event_id,
                order_id=order_id,
                resource_href=resource_href,
                client_factory=client_factory,
            )

        if event_type in (EVENT_ORDER_CANCEL, EVENT_ORDER_FAILURE):
            return _manejar_cancelacion(
                restaurante=restaurante,
                evento=evento,
                event_id=event_id,
                order_id=order_id,
                event_type=event_type,
            )

        if event_type == EVENT_STORE_STATUS_CHANGED:
            return _manejar_estado_tienda(
                integracion=integracion,
                evento=evento,
                event_id=event_id,
                payload=payload,
            )

        _marcar_evento(evento, UberEatsWebhookEvent.ESTADO_IGNORADO)
        return _resultado(
            200,
            'ignored_event_type',
            event_id=event_id,
            detail=f'Tipo de evento no soportado: {event_type or "(vacío)"}.',
        )

    except UberEatsAPIError as exc:
        if exc.is_retryable:
            _marcar_evento(
                evento,
                UberEatsWebhookEvent.ESTADO_ERROR,
                error_detalle=f'Error reintentable de Uber: {exc}',
            )
            return _resultado(
                503,
                'retryable_uber_error',
                event_id=event_id,
                detail=str(exc),
            )
        _marcar_evento(
            evento, UberEatsWebhookEvent.ESTADO_ERROR, error_detalle=f'Error Uber: {exc}'
        )
        return _resultado(
            200, 'uber_error', event_id=event_id, detail=str(exc)
        )
    except UberEatsConfigError as exc:
        _marcar_evento(
            evento, UberEatsWebhookEvent.ESTADO_ERROR, error_detalle=f'Config: {exc}'
        )
        return _resultado(200, 'uber_config_error', event_id=event_id, detail=str(exc))
    except Exception as exc:  # pragma: no cover - contención defensiva
        logger.exception('Fallo inesperado procesando webhook Uber Eats %s', event_id)
        _marcar_evento(
            evento, UberEatsWebhookEvent.ESTADO_ERROR, error_detalle=str(exc)
        )
        return _resultado(200, 'processing_error', event_id=event_id, detail=str(exc))


def _reclamar_evento(
    restaurante,
    event_id: str,
    event_type: str,
    resource_id: str,
    uber_store_id: str,
    payload: Dict[str, Any],
) -> Tuple[UberEatsWebhookEvent, bool]:
    """
    Obtiene o crea el registro idempotente del evento.

    Retorna `(evento, creado)`. Ante una carrera (`IntegrityError`) devuelve el
    evento ya persistido por el otro worker.
    """
    evento = UberEatsWebhookEvent.all_objects.filter(event_id=event_id).first()
    if evento is not None:
        return evento, False

    try:
        with transaction.atomic():
            evento = UberEatsWebhookEvent.all_objects.create(
                restaurante=restaurante,
                event_id=event_id,
                event_type=event_type,
                resource_id=resource_id,
                uber_store_id=uber_store_id,
                payload=payload,
                estado=UberEatsWebhookEvent.ESTADO_RECIBIDO,
            )
        return evento, True
    except IntegrityError:
        evento = UberEatsWebhookEvent.all_objects.filter(event_id=event_id).first()
        if evento is None:  # pragma: no cover - carrera extrema
            raise
        return evento, False


def _marcar_evento(
    evento: UberEatsWebhookEvent,
    estado: str,
    error_detalle: str = '',
) -> UberEatsWebhookEvent:
    """Persiste el estado final del evento con su detalle de error."""
    evento.estado = estado
    campos = ['estado']
    if estado == UberEatsWebhookEvent.ESTADO_ERROR:
        evento.error_detalle = _truncar(error_detalle, MAX_ERROR_LEN)
        campos.append('error_detalle')
    else:
        evento.error_detalle = ''
        campos.append('error_detalle')
    if estado in ESTADOS_WEBHOOK_TERMINALES:
        evento.procesado_en = timezone.now()
        campos.append('procesado_en')
    evento.save(update_fields=campos)
    return evento


def _manejar_notificacion_orden(
    integracion: IntegracionUberEats,
    restaurante,
    evento: UberEatsWebhookEvent,
    event_id: str,
    order_id: str,
    resource_href: Any,
    client_factory: Any,
) -> Dict[str, Any]:
    """Descarga la orden completa desde Uber y la ingesta en el POS."""
    if not order_id:
        _marcar_evento(
            evento,
            UberEatsWebhookEvent.ESTADO_ERROR,
            error_detalle='El webhook no incluye meta.resource_id.',
        )
        return _resultado(
            400,
            'invalid_payload',
            event_id=event_id,
            detail='El webhook no incluye meta.resource_id.',
        )

    fabrica = client_factory or UberEatsClient.for_integracion
    cliente_uber = fabrica(integracion)

    order_payload = cliente_uber.get_order(
        order_id,
        expand='carts,payment,deliveries',
        resource_href=resource_href or None,
    )

    ok, orden, mensaje, repetido = ingestar_orden_uber_eats(
        integracion, order_payload, client=cliente_uber
    )

    if not ok:
        _marcar_evento(
            evento, UberEatsWebhookEvent.ESTADO_ERROR, error_detalle=mensaje
        )
        return _resultado(
            200, 'ingest_failed', event_id=event_id, detail=mensaje
        )

    _marcar_evento(evento, UberEatsWebhookEvent.ESTADO_PROCESADO)
    _marcar_sincronizacion(integracion)
    return _resultado(
        200,
        'order_ingested_duplicate' if repetido else 'order_ingested',
        event_id=event_id,
        orden_id=orden.id if orden else None,
        detail=mensaje,
    )


def _manejar_cancelacion(
    restaurante,
    evento: UberEatsWebhookEvent,
    event_id: str,
    order_id: str,
    event_type: str,
) -> Dict[str, Any]:
    """Propaga una cancelación/falla de Uber a la orden local del mismo tenant."""
    orden = None
    if order_id:
        orden = Orden.objects.filter(
            restaurante=restaurante,
            canal_venta=Orden.CANAL_UBER_EATS,
            order_id_externo=order_id,
        ).first()

    if orden is not None:
        orden.estado = Orden.ESTADO_ELIMINADA
        orden.uber_order_state = (
            Orden.UBER_STATE_CANCELED
            if event_type == EVENT_ORDER_CANCEL
            else Orden.UBER_STATE_FAILED
        )
        _guardar_estado_orden(orden, ['estado', 'uber_order_state'])

    _marcar_evento(evento, UberEatsWebhookEvent.ESTADO_PROCESADO)
    return _resultado(
        200,
        'order_canceled' if evento.event_type == EVENT_ORDER_CANCEL else 'order_failed',
        event_id=event_id,
        orden_id=orden.id if orden else None,
        detail='' if orden else f'Sin orden local para {order_id}.',
    )


def _manejar_estado_tienda(
    integracion: IntegracionUberEats,
    evento: UberEatsWebhookEvent,
    event_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Refleja el cambio de estado de tienda notificado por Uber."""
    meta = payload.get('meta') if isinstance(payload.get('meta'), dict) else {}
    status = _truncar(meta.get('status') or payload.get('status'), 16).upper()

    if status not in UBER_ESTADO_TIENDA_VALIDOS:
        _marcar_evento(
            evento,
            UberEatsWebhookEvent.ESTADO_IGNORADO,
            error_detalle=f'Estado de tienda no reconocido: {status!r}',
        )
        return _resultado(
            200,
            'store_status_unrecognized',
            event_id=event_id,
            detail=f'Estado de tienda no reconocido: {status!r}',
        )

    integracion.estado_tienda_uber = status
    _marcar_sincronizacion(integracion, campos_extra=('estado_tienda_uber',))

    _marcar_evento(evento, UberEatsWebhookEvent.ESTADO_PROCESADO)
    return _resultado(
        200, 'store_status_updated', event_id=event_id, detail=status
    )
