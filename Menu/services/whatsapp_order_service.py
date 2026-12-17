"""
Menu/services/whatsapp_order_service.py

Ingesta fail-closed de órdenes provenientes del bot de WhatsApp (`CHATBOT_MAINCH_V1`).

Diseño (AGENTS.md §2):

- El tenant se resuelve **exclusivamente** desde el header `X-Mainch-Key-Id`
  (`IntegracionWhatsApp.key_id` con `activo=True`). Nunca hay fallback a un
  restaurante por defecto, y cualquier `restaurante_id` del payload o query
  string se ignora por completo.
- Autenticación: HMAC-SHA256 sobre `f"{timestamp_raw}." + body_crudo` con el
  `webhook_secret` descifrado del tenant, comparado con `hmac.compare_digest`,
  más ventana de replay de ±300 segundos sobre `X-Mainch-Timestamp`.
- Idempotencia: índice único condicional `(restaurante, canal_venta, order_id_externo)`.
  Un reintento del bot devuelve la orden existente con `repetido=True`.
- Precios: `Decimal` estricto con `ROUND_HALF_UP`. El precio unitario sale de
  `get_precio_para_canal(Orden.CANAL_WHATSAPP)` (que a su vez cae a `valor` /
  `precio_menus` cuando no hay price-tier del canal), igual que en `crear_orden`.
- Stock: cada ítem se valida contra el tenant antes de crear la orden; si alguno
  está `agotado=True` o `activo=False` se rechaza todo con 409 estructurado.
- Turno: se respeta `Restaurante.modulo_cajeros`. Con el módulo apagado la orden
  queda con `turno=None`. Con el módulo prendido se asocia el turno abierto más
  reciente del tenant si existe (nunca se inventa un turno fantasma).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from django.db import IntegrityError, transaction

from Menu.models import (
    IntegracionWhatsApp,
    Menu,
    Orden,
    OrdenItem,
    Plato,
    Restaurante,
    TurnoCaja,
)

logger = logging.getLogger(__name__)

# Ventana de replay permitida para `X-Mainch-Timestamp` (segundos).
MAX_TIMESTAMP_DRIFT_SECONDS = 300

# Tope defensivo de líneas por pedido para evitar payloads abusivos.
MAX_ITEMS_POR_ORDEN = 200

# Tope defensivo de cantidad por línea.
MAX_CANTIDAD_POR_ITEM = 999

# Tope de `OrdenItem.notas` (CharField max_length=255).
MAX_NOTAS_LEN = 255

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

KIND_PLATO = "plato"
KINDS_COMBO = ("combo", "menu")

RE_SIGNATURE = re.compile(r"^(sha256=[0-9a-fA-F]{64})$")


class WhatsAppOrderError(Exception):
    """Error de dominio con status HTTP, código estructurado y payload extra."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: str = "invalid_payload",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = int(status_code)
        self.code = code
        self.extra = dict(extra or {})


def _cuantizar(valor: Decimal) -> Decimal:
    """Cuantiza a 2 decimales con ROUND_HALF_UP (regla monetaria del proyecto)."""
    return Decimal(valor).quantize(CENT, rounding=ROUND_HALF_UP)


def _a_decimal(valor: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
    """Convierte un valor monetario a Decimal sin pasar jamás por float."""
    if isinstance(valor, Decimal):
        return valor
    if valor is None:
        return default
    if isinstance(valor, bool):
        return default
    if isinstance(valor, int):
        return Decimal(valor)
    texto = str(valor).strip()
    if not texto:
        return default
    try:
        return Decimal(texto)
    except (InvalidOperation, ValueError):
        return default


# ==============================================================================
# Autenticación fail-closed
# ==============================================================================
def _header(request: Any, nombre: str) -> str:
    """Lee un header de forma tolerante (Django 2.2+ headers / META clásico)."""
    headers = getattr(request, "headers", None)
    if headers is not None:
        valor = headers.get(nombre)
        if valor is not None:
            return str(valor).strip()
    meta_key = "HTTP_" + nombre.upper().replace("-", "_")
    return str(getattr(request, "META", {}).get(meta_key, "") or "").strip()


def autenticar_solicitud_whatsapp(request: Any) -> Tuple[Restaurante, IntegracionWhatsApp]:
    """
    Verifica la firma HMAC-SHA256 y la ventana de replay de una solicitud.

    Fail-closed: cualquier header ausente, key desconocida/inactiva, secret
    vacío, timestamp fuera de ventana o firma inválida lanza
    `WhatsAppOrderError(..., status_code=401, code="unauthorized")`.

    Returns:
        (restaurante, integracion) donde `restaurante` salió de la integración.
    """
    key_id = _header(request, "X-Mainch-Key-Id")
    timestamp_raw = _header(request, "X-Mainch-Timestamp")
    firma = _header(request, "X-Mainch-Signature")

    if not key_id or not timestamp_raw or not firma:
        raise WhatsAppOrderError(
            "Faltan headers de autenticación.",
            status_code=401,
            code="unauthorized",
        )

    try:
        timestamp = int(timestamp_raw)
    except (TypeError, ValueError):
        raise WhatsAppOrderError(
            "Timestamp inválido.",
            status_code=401,
            code="unauthorized",
        )

    if abs(int(time.time()) - timestamp) > MAX_TIMESTAMP_DRIFT_SECONDS:
        raise WhatsAppOrderError(
            "Timestamp fuera de ventana.",
            status_code=401,
            code="unauthorized",
        )

    integracion = (
        IntegracionWhatsApp.all_objects.select_related("restaurante")
        .filter(key_id=key_id, activo=True)
        .first()
    )
    if integracion is None:
        raise WhatsAppOrderError(
            "Credenciales de integración inválidas.",
            status_code=401,
            code="unauthorized",
        )

    restaurante = integracion.restaurante
    if restaurante is None or not getattr(restaurante, "activo", True):
        raise WhatsAppOrderError(
            "Integración no disponible para este restaurante.",
            status_code=401,
            code="unauthorized",
        )

    secreto = integracion.get_webhook_secret()
    if not secreto:
        raise WhatsAppOrderError(
            "Credenciales de integración inválidas.",
            status_code=401,
            code="unauthorized",
        )

    if not RE_SIGNATURE.match(firma):
        raise WhatsAppOrderError(
            "Firma inválida.",
            status_code=401,
            code="unauthorized",
        )

    body = getattr(request, "body", b"") or b""
    mensaje = f"{timestamp_raw}.".encode("utf-8") + body
    esperada = "sha256=" + hmac.new(
        secreto.encode("utf-8"), mensaje, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(esperada, firma):
        raise WhatsAppOrderError(
            "Firma inválida.",
            status_code=401,
            code="unauthorized",
        )

    return restaurante, integracion


# ==============================================================================
# Normalización / validación del payload
# ==============================================================================
def _normalizar_texto(valor: Any, max_len: int) -> str:
    if valor is None:
        return ""
    texto = str(valor).strip()
    return texto[:max_len]


def _validar_payload(payload: Any) -> Tuple[str, str, str, str, List[Dict[str, Any]]]:
    """
    Valida la forma del payload y devuelve los campos normalizados.

    Raises: WhatsAppOrderError(400, "invalid_payload").
    """
    if not isinstance(payload, dict):
        raise WhatsAppOrderError(
            "Payload inválido: se esperaba un objeto JSON.",
            status_code=400,
            code="invalid_payload",
        )

    order_id_externo = _normalizar_texto(payload.get("order_id_externo"), 100)
    if not order_id_externo:
        raise WhatsAppOrderError(
            "Falta 'order_id_externo'.",
            status_code=400,
            code="invalid_payload",
        )

    items_raw = payload.get("items")
    if not isinstance(items_raw, list) or not items_raw:
        raise WhatsAppOrderError(
            "La orden debe incluir 'items' no vacío.",
            status_code=400,
            code="invalid_payload",
        )
    if len(items_raw) > MAX_ITEMS_POR_ORDEN:
        raise WhatsAppOrderError(
            "Demasiados ítems en la orden.",
            status_code=400,
            code="invalid_payload",
        )

    items: List[Dict[str, Any]] = []
    for idx, raw in enumerate(items_raw):
        if not isinstance(raw, dict):
            raise WhatsAppOrderError(
                f"Ítem #{idx} inválido.",
                status_code=400,
                code="invalid_payload",
            )

        kind_raw = str(raw.get("kind") or "").strip().lower()
        if kind_raw == KIND_PLATO:
            kind = KIND_PLATO
        elif kind_raw in KINDS_COMBO:
            kind = "combo"
        else:
            raise WhatsAppOrderError(
                f"Ítem #{idx} con 'kind' inválido: {kind_raw!r}.",
                status_code=400,
                code="invalid_payload",
            )

        pos_id_raw = raw.get("pos_id")
        if isinstance(pos_id_raw, bool):
            pos_id = None
        elif isinstance(pos_id_raw, int):
            pos_id = pos_id_raw
        elif isinstance(pos_id_raw, str) and pos_id_raw.strip().isdigit():
            pos_id = int(pos_id_raw.strip())
        else:
            pos_id = None
        if pos_id is None or pos_id <= 0:
            raise WhatsAppOrderError(
                f"Ítem #{idx} con 'pos_id' inválido.",
                status_code=400,
                code="invalid_payload",
            )

        cantidad_raw = raw.get("cantidad")
        if isinstance(cantidad_raw, bool):
            cantidad = None
        elif isinstance(cantidad_raw, int):
            cantidad = cantidad_raw
        elif isinstance(cantidad_raw, str) and cantidad_raw.strip().isdigit():
            cantidad = int(cantidad_raw.strip())
        else:
            cantidad = None
        if cantidad is None or cantidad <= 0 or cantidad > MAX_CANTIDAD_POR_ITEM:
            raise WhatsAppOrderError(
                f"Ítem #{idx} con 'cantidad' inválida.",
                status_code=400,
                code="invalid_payload",
            )

        items.append(
            {
                "kind": kind,
                "pos_id": pos_id,
                "cantidad": cantidad,
                "notas": _normalizar_texto(raw.get("notas"), MAX_NOTAS_LEN),
                "nombre": _normalizar_texto(raw.get("nombre"), 120),
            }
        )

    return (
        order_id_externo,
        _normalizar_texto(payload.get("cliente"), 60),
        _normalizar_texto(payload.get("telefono_cliente"), 40),
        _normalizar_texto(payload.get("detalles_entrega"), 255),
        items,
    )


def _precio_unitario_para_canal(entidad: Any) -> Decimal:
    """Precio unitario del canal WhatsApp, cuantizado con ROUND_HALF_UP."""
    precio = entidad.get_precio_para_canal(Orden.CANAL_WHATSAPP)
    precio_dec = _a_decimal(precio, ZERO) or ZERO
    if precio_dec < ZERO:
        precio_dec = ZERO
    return _cuantizar(precio_dec)


def _resolver_items(
    restaurante: Restaurante, items: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Resuelve cada línea contra el catálogo del tenant.

    Returns:
        (lineas_resueltas, items_agotados)

    Raises:
        WhatsAppOrderError(400, "item_not_found") si un ítem no existe en el tenant.
    """
    lineas: List[Dict[str, Any]] = []
    agotados: List[Dict[str, Any]] = []

    for item in items:
        kind = item["kind"]
        pos_id = item["pos_id"]

        if kind == KIND_PLATO:
            entidad = (
                Plato.all_objects.filter(restaurante=restaurante, id=pos_id)
                .first()
            )
            if entidad is None:
                raise WhatsAppOrderError(
                    f"Ítem 'plato' con pos_id={pos_id} no existe en el catálogo.",
                    status_code=400,
                    code="item_not_found",
                    extra={"pos_id": pos_id, "kind": kind},
                )
            activo = bool(getattr(entidad, "activo", True))
            agotado = bool(getattr(entidad, "agotado", False))
        else:
            entidad = (
                Menu.all_objects.filter(restaurante=restaurante, id=pos_id)
                .first()
            )
            if entidad is None:
                raise WhatsAppOrderError(
                    f"Ítem 'combo' con pos_id={pos_id} no existe en el catálogo.",
                    status_code=400,
                    code="item_not_found",
                    extra={"pos_id": pos_id, "kind": kind},
                )
            activo = bool(getattr(entidad, "activo", True))
            agotado = bool(getattr(entidad, "agotado", False))

        if agotado or not activo:
            agotados.append(
                {
                    "kind": kind,
                    "pos_id": pos_id,
                    "nombre": item["nombre"] or getattr(entidad, "nombre", ""),
                }
            )
            continue

        lineas.append(
            {
                "kind": kind,
                "entidad": entidad,
                "cantidad": item["cantidad"],
                "notas": item["notas"],
                "precio_unitario": _precio_unitario_para_canal(entidad),
            }
        )

    return lineas, agotados


def _turno_abierto(restaurante: Restaurante) -> Optional[TurnoCaja]:
    """Turno abierto más reciente del tenant, o None (nunca inventa uno)."""
    return (
        TurnoCaja.all_objects.filter(
            restaurante=restaurante,
            estado=TurnoCaja.ESTADO_ABIERTO,
        )
        .order_by("-fecha_apertura", "-id")
        .first()
    )


# ==============================================================================
# Servicio principal
# ==============================================================================
def _crear_orden(
    restaurante: Restaurante,
    order_id_externo: str,
    cliente: str,
    telefono_cliente: str,
    detalles_entrega: str,
    lineas: List[Dict[str, Any]],
) -> Orden:
    """Persiste la orden y sus líneas dentro de una transacción ya abierta."""
    monto_total = ZERO
    for linea in lineas:
        subtotal = _cuantizar(linea["precio_unitario"] * Decimal(linea["cantidad"]))
        linea["subtotal"] = subtotal
        monto_total = _cuantizar(monto_total + subtotal)

    turno = None
    if bool(getattr(restaurante, "modulo_cajeros", True)):
        turno = _turno_abierto(restaurante)

    orden = Orden.all_objects.create(
        restaurante=restaurante,
        cliente=cliente or "Cliente WhatsApp",
        estado=Orden.ESTADO_EN_CURSO,
        canal_venta=Orden.CANAL_WHATSAPP,
        tipo_servicio="mostrador",
        tipo_pago=None,
        order_id_externo=order_id_externo,
        telefono_cliente=telefono_cliente,
        detalles_entrega=detalles_entrega,
        monto_total=monto_total,
        descuento=ZERO,
        descuento_promocion=ZERO,
        turno=turno,
        cajero=None,
        comanda_impresa_en=None,
    )

    # `bulk_create` omite `save()`, así que cada campo se asigna explícitamente
    # (incluido `restaurante`, obligatorio por AGENTS.md §4) y se preservan
    # líneas duplicadas con notas distintas como filas separadas.
    items_objs = []
    for linea in lineas:
        entidad = linea["entidad"]
        es_plato = linea["kind"] == KIND_PLATO
        items_objs.append(
            OrdenItem(
                restaurante=restaurante,
                orden=orden,
                plato=entidad if es_plato else None,
                menu=None if es_plato else entidad,
                cantidad=linea["cantidad"],
                precio_unitario=linea["precio_unitario"],
                notas=linea["notas"],
            )
        )
    OrdenItem.all_objects.bulk_create(items_objs)
    return orden


def procesar_orden_whatsapp(
    restaurante: Restaurante, payload: dict
) -> Tuple[Orden, bool, bool]:
    """
    Procesa una orden de WhatsApp de forma atómica e idempotente.

    Returns:
        (orden, repetido, bot_total_mismatch)

    Raises:
        WhatsAppOrderError ante payload inválido, ítems fuera del tenant o
        productos agotados/inactivos.
    """
    (
        order_id_externo,
        cliente,
        telefono_cliente,
        detalles_entrega,
        items,
    ) = _validar_payload(payload)

    bot_total_raw = payload.get("bot_total_clp")
    bot_total_dec = _a_decimal(bot_total_raw, None)

    def _mismatch(orden: Orden) -> bool:
        if bot_total_dec is None:
            return bool(str(bot_total_raw or "").strip())
        return _cuantizar(bot_total_dec) != _cuantizar(orden.monto_total or ZERO)

    existente = (
        Orden.all_objects.filter(
            restaurante=restaurante,
            canal_venta=Orden.CANAL_WHATSAPP,
            order_id_externo=order_id_externo,
        )
        .first()
    )
    if existente is not None:
        return existente, True, _mismatch(existente)

    lineas, agotados = _resolver_items(restaurante, items)
    if agotados:
        raise WhatsAppOrderError(
            "Uno o más productos están agotados o inactivos.",
            status_code=409,
            code="ITEM_OUT_OF_STOCK",
            extra={"items": agotados},
        )

    try:
        with transaction.atomic():
            orden = _crear_orden(
                restaurante=restaurante,
                order_id_externo=order_id_externo,
                cliente=cliente,
                telefono_cliente=telefono_cliente,
                detalles_entrega=detalles_entrega,
                lineas=lineas,
            )
    except IntegrityError:
        # Carrera de idempotencia: otro request creó la misma orden.
        existente = (
            Orden.all_objects.filter(
                restaurante=restaurante,
                canal_venta=Orden.CANAL_WHATSAPP,
                order_id_externo=order_id_externo,
            )
            .first()
        )
        if existente is None:
            raise
        return existente, True, _mismatch(existente)

    return orden, False, _mismatch(orden)


def serializar_respuesta_orden(
    orden: Orden, repetido: bool, bot_total_mismatch: bool
) -> Dict[str, Any]:
    """Payload JSON de éxito compartido por 201 (nueva) y 200 (repetida)."""
    return {
        "ok": True,
        "repetido": bool(repetido),
        "orden_id": orden.id,
        "order_id_externo": orden.order_id_externo,
        "estado": orden.estado,
        "canal_venta": orden.canal_venta,
        "monto_total": str(_cuantizar(orden.monto_total or ZERO)),
        "bot_total_mismatch": bool(bot_total_mismatch),
    }
