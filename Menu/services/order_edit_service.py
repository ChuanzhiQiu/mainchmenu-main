"""
Servicio de dominio para editar órdenes en estado ``En curso`` (ODD editar-ordenes-en-curso).

Reglas de la casa (ver AGENTS.md §2, §3 y §7):
- Aislamiento multi-tenant estricto: toda consulta y todo ``OrdenItem`` creado queda
  acotado al ``restaurante`` recibido; jamás se confía en un ``restaurante_id`` del payload.
- Aritmética monetaria exclusivamente ``Decimal`` con ``ROUND_HALF_UP`` (nunca ``float``).
- Solo se editan órdenes ``En curso`` sin stock descontado, sin origen externo y sin pagos.
"""

import json
import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from django.db import transaction
from django.utils import timezone

from Menu.models import (
    Cajero,
    Menu,
    MenuPrecioCanal,
    Mesa,
    Orden,
    OrdenItem,
    Pago,
    Plato,
    PlatoPrecioCanal,
    Restaurante,
    TurnoCaja,
)
from Menu.services.pricing_service import resolver_precio_y_promo_item
from Menu.utils import imprimir_comanda

logger = logging.getLogger(__name__)

CERO = Decimal("0.00")
DOS_DECIMALES = Decimal("0.01")

# Descripciones legibles para los cambios de metadatos en la comanda impresa.
ETIQUETAS_META = {
    "cliente": "Cliente",
    "mesa": "Mesa",
    "entrega": "Entrega",
    "descuento": "Descuento",
}


class OrderEditError(Exception):
    """Error de dominio al editar una orden, con status HTTP y código estable."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: str = "",
        extra: Optional[dict] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.extra = extra


def _cuantizar(valor: Decimal) -> Decimal:
    """Cuantiza un monto a 2 decimales con redondeo bancario-comercial HALF_UP."""
    return valor.quantize(DOS_DECIMALES, rounding=ROUND_HALF_UP)


def _texto_o_vacio(valor) -> str:
    """Normaliza un valor opcional a string recortado (``None`` -> ``''``)."""
    if valor is None:
        return ""
    return str(valor).strip()


MAX_LARGO_NOTAS = 255


def _parsear_notas(valor) -> str:
    """Normaliza las notas de un ítem (recortadas, tope ``OrdenItem.notas.max_length``)."""
    return _texto_o_vacio(valor)[:MAX_LARGO_NOTAS]


def _sufijo_notas(notas: str) -> str:
    """Devuelve `` (notas)`` para la comanda, o ``''`` si el ítem no trae notas."""
    notas = _parsear_notas(notas)
    return f" ({notas})" if notas else ""

def formatear_resumen_cambio(cambio: dict) -> str:
    """
    Formatea una entrada del diff de edición en una línea compacta para cocina.

    Ejemplos: ``+2 Empanada``, ``-1 Coca-Cola``, ``Cliente: Ana``,
    ``Mesa: Mesa 4``, ``Entrega: Sin cebolla``, ``Descuento: $1.000``.
    """
    if not isinstance(cambio, dict):
        return str(cambio or "").strip()

    accion = (cambio.get("accion") or "").strip()
    if accion in ("agregar", "aumentar", "reducir", "quitar"):
        delta = cambio.get("delta", 0) or 0
        nombre = (cambio.get("nombre") or cambio.get("texto") or "").strip()
        try:
            delta_int = int(delta)
        except (TypeError, ValueError):
            delta_int = 0
        sufijo = _sufijo_notas(cambio.get("notas") or "")
        if nombre:
            return f"{delta_int:+d} {nombre}{sufijo}"
        return f"{delta_int:+d}{sufijo}"

    if accion in ("cliente", "mesa", "entrega", "descuento"):
        etiqueta = cambio.get("etiqueta") or ETIQUETAS_META.get(accion, accion.capitalize())
        nuevo = cambio.get("nuevo")
        anterior = cambio.get("anterior")
        valor = nuevo if nuevo not in (None, "") else anterior
        if valor is None or valor == "":
            valor = "-"
        return f"{etiqueta}: {valor}"

    return (cambio.get("texto") or "").strip()


def validar_orden_editable(orden: Orden, restaurante: Restaurante) -> None:
    """
    Verifica que la orden pueda editarse sin romper integridad de caja/inventario.

    Lanza ``OrderEditError`` con el status y código correspondiente al primer
    impedimento encontrado (estado, stock, origen externo o pagos registrados).
    """
    if orden.estado != Orden.ESTADO_EN_CURSO:
        raise OrderEditError(
            "No se puede editar una orden entregada o eliminada.",
            status_code=409,
            code="estado_no_editable",
        )

    if orden.stock_descontado:
        raise OrderEditError(
            "No se puede editar una orden cuyo inventario ya fue descontado.",
            status_code=409,
            code="stock_descontado",
        )

    # Las órdenes de plataformas externas no se editan desde el POS. La excepción son
    # las órdenes WhatsApp: nacen con ``order_id_externo`` (id del bot) pero su cocina
    # se opera en el POS, por lo que sí deben poder corregirse mientras estén en curso.
    if orden.canal_venta != Orden.CANAL_WHATSAPP and (
        orden.canal_venta in (Orden.CANAL_UBER_EATS, Orden.CANAL_PEDIDOS_YA)
        or bool(orden.order_id_externo)
    ):
        raise OrderEditError(
            "Las órdenes de plataformas externas no se pueden editar.",
            status_code=403,
            code="orden_externa",
        )

    if Pago.all_objects.filter(orden=orden, restaurante=restaurante).exists():
        raise OrderEditError(
            "No se puede editar una orden que ya tiene pagos registrados.",
            status_code=409,
            code="tiene_pagos",
        )


def _parsear_descuento(raw_descuento) -> Decimal:
    """Parsea el descuento manual con la misma estrictez que ``crear_orden``."""
    if raw_descuento is None or isinstance(raw_descuento, bool):
        if isinstance(raw_descuento, bool):
            raise OrderEditError(
                "El descuento debe ser un valor numérico válido y no negativo."
            )
        return CERO

    texto = str(raw_descuento).strip()
    if texto == "":
        return CERO

    try:
        descuento = Decimal(texto)
        if not descuento.is_finite() or descuento < CERO:
            raise OrderEditError(
                "El descuento debe ser un valor numérico válido y no negativo."
            )
        # Fuera de rango para DecimalField(max_digits=12, decimal_places=2)
        if descuento > Decimal("9999999999.99"):
            raise OrderEditError(
                "El descuento ingresado es inválido.",
                status_code=400,
                code="descuento_invalido",
            )
        return _cuantizar(descuento)
    except (InvalidOperation, ValueError, TypeError):
        raise OrderEditError(
            "El descuento ingresado es inválido.",
            status_code=400,
            code="descuento_invalido",
        )


def _parsear_items(data: dict) -> List[Tuple[str, int, int, str]]:
    """
    Extrae ``(tipo, obj_id, cantidad, notas)`` del payload (formato nuevo y legacy).

    Consolida duplicados sumando cantidades solo cuando coinciden ``tipo``, ``obj_id``
    y ``notas``; dos líneas del mismo plato con notas distintas permanecen separadas.
    """
    orden_items: List[Tuple[str, int, int, str]] = []

    def _agregar(tipo: str, obj_id: int, cantidad: int, notas: str = "") -> None:
        for indice, (tipo_prev, id_prev, cantidad_prev, notas_prev) in enumerate(orden_items):
            if tipo_prev == tipo and id_prev == obj_id and notas_prev == notas:
                orden_items[indice] = (
                    tipo_prev, id_prev, cantidad_prev + cantidad, notas_prev
                )
                return
        orden_items.append((tipo, obj_id, cantidad, notas))

    items_payload = data.get("items")
    if items_payload is not None:
        if not isinstance(items_payload, list):
            raise OrderEditError("El campo 'items' debe ser una lista.")

        for item in items_payload:
            if not isinstance(item, dict):
                raise OrderEditError("Cada ítem debe ser un objeto válido.")

            try:
                cantidad = int(item.get("cantidad", 1))
            except (ValueError, TypeError):
                raise OrderEditError("Cantidad no válida.")
            if cantidad <= 0:
                raise OrderEditError("La cantidad debe ser mayor a cero.")

            tipo = item.get("tipo")
            raw_id = item.get("id")
            if raw_id is None:
                raw_id = item.get("plato_id") or item.get("menu_id")
            if not tipo:
                if "plato_id" in item:
                    tipo = "plato"
                elif "menu_id" in item:
                    tipo = "menu"
                else:
                    tipo = "plato"

            if raw_id is None or str(raw_id).strip() == "":
                raise OrderEditError("ID de ítem obligatorio.")

            try:
                obj_id = int(raw_id)
            except (ValueError, TypeError):
                raise OrderEditError(
                    f"ID de ítem inválido: '{raw_id}'. Se esperaba un número entero."
                )

            if tipo not in ("plato", "menu"):
                raise OrderEditError(f"Tipo de ítem no válido: '{tipo}'.")
            notas = _parsear_notas(item.get("notas"))
            _agregar(tipo, obj_id, cantidad, notas)

    for campo, tipo in (("platos", "plato"), ("menus", "menu")):
        crudo = data.get(campo)
        if not crudo:
            continue
        try:
            diccionario = json.loads(crudo) if isinstance(crudo, str) else crudo
        except Exception as exc:  # pragma: no cover - payload legacy corrupto
            logger.warning("Error parseando '%s' legacy al editar orden: %s", campo, exc)
            continue
        if not isinstance(diccionario, dict):
            continue
        for clave, info in diccionario.items():
            cant = info.get("cantidad", 1) if isinstance(info, dict) else info
            try:
                cant = int(cant)
            except (ValueError, TypeError):
                cant = 0
            if cant <= 0:
                raise OrderEditError("Cantidad no puede ser menor o igual a cero.")
            try:
                obj_id = int(clave)
            except (ValueError, TypeError):
                raise OrderEditError(
                    "Plato no encontrado." if tipo == "plato" else "Menú no encontrado."
                )
            notas = _parsear_notas(info.get("notas")) if isinstance(info, dict) else ""
            _agregar(tipo, obj_id, cant, notas)

    if not orden_items:
        raise OrderEditError("La orden debe contener al menos un ítem.")

    return orden_items


def _resolver_mesa_y_servicio(
    data: dict,
    orden: Orden,
    restaurante: Restaurante,
    modulo_salones_habilitado: bool,
) -> Tuple[Optional[Mesa], str]:
    """Resuelve la mesa y el tipo de servicio resultantes de la edición."""
    if orden.es_delivery:
        return None, "delivery"

    if not modulo_salones_habilitado:
        return orden.mesa, orden.tipo_servicio

    if "mesa_id" not in data:
        return orden.mesa, orden.tipo_servicio

    raw_mesa_id = data.get("mesa_id")
    if raw_mesa_id in (None, "", "null", "None"):
        return None, "mostrador"

    try:
        mesa = Mesa.all_objects.get(id=int(raw_mesa_id), restaurante=restaurante)
    except (Mesa.DoesNotExist, ValueError, TypeError):
        raise OrderEditError(
            "La mesa seleccionada no existe o no pertenece a este restaurante."
        )
    return mesa, "salon"


def _resolver_contexto_caja(
    data: dict,
    restaurante: Restaurante,
    cajero_id: Optional[int],
    turno_id: Optional[int],
) -> Tuple[Optional[Cajero], Optional[TurnoCaja]]:
    """Resolver el cajero activo y el turno abierto del tenant (o ``None``)."""
    cajero_raw = cajero_id if cajero_id is not None else data.get("cajero_id")
    cajero_activo = None
    if cajero_raw not in (None, ""):
        try:
            cajero_activo = Cajero.all_objects.filter(
                id=int(cajero_raw), restaurante=restaurante, activo=True
            ).first()
        except (ValueError, TypeError):
            cajero_activo = None

    turno_activo = None
    if turno_id not in (None, ""):
        try:
            turno_activo = TurnoCaja.all_objects.filter(
                id=int(turno_id),
                restaurante=restaurante,
                estado=TurnoCaja.ESTADO_ABIERTO,
            ).first()
        except (ValueError, TypeError):
            turno_activo = None

    if turno_activo is None and cajero_activo is not None:
        turno_activo = (
            TurnoCaja.all_objects.filter(
                restaurante=restaurante,
                cajero=cajero_activo,
                estado=TurnoCaja.ESTADO_ABIERTO,
            )
            .order_by("-fecha_apertura")
            .first()
        )

    return cajero_activo, turno_activo


def editar_orden_en_curso(
    orden_id: int,
    restaurante: Restaurante,
    data: Any,
    *,
    es_admin: bool = False,
    modulo_cajeros: bool = True,
    modulo_salones_habilitado: bool = True,
    cajero_id: Optional[int] = None,
    turno_id: Optional[int] = None,
    cajero_bloqueado: bool = False,
) -> Dict[str, Any]:
    """
    Aplica una edición atómica a una orden ``En curso`` del tenant.

    Returns:
        dict: ``{"orden": Orden, "sin_cambios": bool, "cambios": list}``.
    """
    if modulo_cajeros and cajero_bloqueado:
        raise OrderEditError(
            "La caja está bloqueada. Desbloquea con tu PIN para editar órdenes.",
            status_code=423,
            code="cajero_bloqueado",
            extra={"bloqueado": True},
        )

    if not isinstance(data, dict):
        raise OrderEditError(
            "Datos de orden inválidos. Se esperaba un objeto JSON o formulario."
        )

    _cajero_activo, turno_activo = _resolver_contexto_caja(
        data, restaurante, cajero_id, turno_id
    )
    if modulo_cajeros and not turno_activo and not es_admin:
        raise OrderEditError(
            "Debe abrir un turno de caja para editar órdenes.",
            status_code=400,
            code="sin_turno",
        )

    with transaction.atomic():
        # IMPORTANTE (PostgreSQL): no combinar `select_for_update()` con
        # `select_related("mesa")`. Como `Orden.mesa` es una FK nullable
        # (`null=True`), Django genera un LEFT OUTER JOIN y PostgreSQL rechaza
        # el lock con: "FOR UPDATE cannot be applied to the nullable side of
        # an outer join". SQLite lo ignora silenciosamente, por lo que el bug
        # solo aparecía en producción.
        orden = (
            Orden.all_objects.select_for_update()
            .filter(id=orden_id, restaurante=restaurante)
            .first()
        )
        if orden is None:
            raise OrderEditError(
                "Orden no encontrada.", status_code=404, code="no_encontrada"
            )

        validar_orden_editable(orden, restaurante)

        # Cargar la mesa actual de forma explícita y tenant-scoped (fuera del
        # SELECT ... FOR UPDATE) para diff de metadatos y liberación.
        if orden.mesa_id:
            orden.mesa = Mesa.all_objects.filter(
                id=orden.mesa_id, restaurante=restaurante
            ).first()
        else:
            orden.mesa = None

        # 1. El canal de venta queda bloqueado: cambiarlo alteraría precios y caja.
        for clave in ("canal_venta", "canal"):
            if clave in data:
                valor = _texto_o_vacio(data.get(clave))
                if valor and valor != orden.canal_venta:
                    raise OrderEditError(
                        "No se permite cambiar el canal de venta al editar una orden.",
                        status_code=400,
                        code="canal_bloqueado",
                    )

        # 2. Metadatos: cliente, detalles de entrega.
        if "cliente" in data:
            cliente = _texto_o_vacio(data.get("cliente"))
            if not cliente:
                raise OrderEditError("El cliente es obligatorio.")
        else:
            cliente = orden.cliente

        if "detalles_entrega" in data:
            detalles_entrega = _texto_o_vacio(data.get("detalles_entrega"))[:255]
        else:
            detalles_entrega = orden.detalles_entrega or ""

        # 3. Mesa y tipo de servicio.
        nueva_mesa, nuevo_tipo_servicio = _resolver_mesa_y_servicio(
            data, orden, restaurante, modulo_salones_habilitado
        )

        # 4. Descuento manual.
        if "descuento" in data:
            descuento_manual = _parsear_descuento(data.get("descuento"))
        else:
            descuento_manual = _cuantizar(orden.descuento or CERO)

        # 5. Ítems solicitados (consolidados y validados).
        items_solicitados = _parsear_items(data)

        plato_ids = {
            obj_id for tipo, obj_id, _, _notas in items_solicitados if tipo == "plato"
        }
        menu_ids = {
            obj_id for tipo, obj_id, _, _notas in items_solicitados if tipo == "menu"
        }

        platos_map = {
            p.id: p
            for p in Plato.all_objects.filter(
                restaurante=restaurante, id__in=plato_ids
            )
        }
        menus_map = {
            m.id: m
            for m in Menu.all_objects.filter(restaurante=restaurante, id__in=menu_ids)
        }

        for tipo, obj_id, _cantidad, _notas in items_solicitados:
            if tipo == "plato" and obj_id not in platos_map:
                raise OrderEditError(f"Plato con ID {obj_id} no existe.")
            if tipo == "menu" and obj_id not in menus_map:
                raise OrderEditError(f"Menú con ID {obj_id} no existe.")

        # 6. Snapshot de los ítems actuales para calcular el delta. La clave incluye
        # las notas: dos líneas del mismo producto con notas distintas son filas
        # independientes y no deben fusionarse al editar.
        prev_map: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        existentes = OrdenItem.all_objects.filter(
            orden=orden, restaurante=restaurante
        ).select_related("plato", "menu")
        for item in existentes:
            notas_item = _parsear_notas(item.notas)
            if item.plato_id:
                clave = ("plato", item.plato_id, notas_item)
                nombre = item.plato.nombre if item.plato else ""
            else:
                clave = ("menu", item.menu_id, notas_item)
                nombre = item.menu.nombre if item.menu else ""
            acumulado = prev_map.get(clave, {}).get("cantidad", 0)
            prev_map[clave] = {"nombre": nombre, "cantidad": acumulado + item.cantidad}

        # 7. Bloqueo de productos agotados: solo si se agregan o aumentan.
        for tipo, obj_id, nueva_cantidad, _notas in items_solicitados:
            obj = platos_map[obj_id] if tipo == "plato" else menus_map[obj_id]
            cantidad_previa = sum(
                info["cantidad"]
                for clave_prev, info in prev_map.items()
                if clave_prev[0] == tipo and clave_prev[1] == obj_id
            )
            if getattr(obj, "agotado", False) and nueva_cantidad > cantidad_previa:
                raise OrderEditError(
                    f"El producto '{obj.nombre}' está agotado y no puede agregarse ni aumentarse.",
                    status_code=400,
                    code="producto_agotado",
                )

        # 8. Precios y promociones del canal original de la orden.
        canal_venta = orden.canal_venta
        tiers_plato = {
            tier.plato_id: tier
            for tier in PlatoPrecioCanal.objects.filter(
                restaurante=restaurante,
                canal=canal_venta,
                disponible=True,
                plato_id__in=plato_ids,
            )
        } if plato_ids else {}
        tiers_menu = {
            tier.menu_id: tier
            for tier in MenuPrecioCanal.all_objects.filter(
                restaurante=restaurante,
                canal=canal_venta,
                disponible=True,
                menu_id__in=menu_ids,
            )
        } if menu_ids else {}

        items_resueltos = []
        for tipo, obj_id, cantidad, notas in items_solicitados:
            if tipo == "plato":
                obj = platos_map[obj_id]
                res = resolver_precio_y_promo_item(
                    obj.valor, cantidad, tiers_plato.get(obj_id)
                )
            else:
                obj = menus_map[obj_id]
                res = resolver_precio_y_promo_item(
                    obj.precio_menus, cantidad, tiers_menu.get(obj_id)
                )
            items_resueltos.append((tipo, obj, cantidad, res, notas))

        subtotal_bruto = sum(
            (res["subtotal_bruto"] for _, _, _, res, _notas in items_resueltos), CERO
        )
        descuento_promos = sum(
            (res["descuento_promocion"] for _, _, _, res, _notas in items_resueltos), CERO
        )
        descuento_promocion_orden = min(
            subtotal_bruto, _cuantizar(descuento_promos)
        )
        descuento_manual_orden = min(
            max(CERO, subtotal_bruto - descuento_promocion_orden),
            _cuantizar(descuento_manual),
        )
        monto_total_calculado = max(
            CERO,
            _cuantizar(subtotal_bruto - descuento_manual_orden - descuento_promocion_orden),
        )

        # 9. Diff estructurado para la comanda de cocina.
        cambios: List[Dict[str, Any]] = []
        nuevas_claves = set()
        for tipo, obj, nueva_cantidad, _res, notas in items_resueltos:
            obj_id = obj.id
            clave = (tipo, obj_id, notas)
            nuevas_claves.add(clave)
            cantidad_previa = prev_map.get(clave, {}).get("cantidad", 0)
            if nueva_cantidad == cantidad_previa:
                continue
            delta = nueva_cantidad - cantidad_previa
            accion = _accion_cambio(cantidad_previa, nueva_cantidad)
            cambio = {
                "accion": accion,
                "tipo": tipo,
                "id": obj_id,
                "nombre": obj.nombre,
                "notas": notas,
                "cantidad_anterior": cantidad_previa,
                "cantidad_nueva": nueva_cantidad,
                "delta": delta,
            }
            cambio["texto"] = formatear_resumen_cambio(cambio)
            cambios.append(cambio)

        for clave, info in prev_map.items():
            if clave in nuevas_claves:
                continue
            tipo, obj_id, notas = clave
            cambio = {
                "accion": "quitar",
                "tipo": tipo,
                "id": obj_id,
                "nombre": info["nombre"],
                "notas": notas,
                "cantidad_anterior": info["cantidad"],
                "cantidad_nueva": 0,
                "delta": -info["cantidad"],
            }
            cambio["texto"] = formatear_resumen_cambio(cambio)
            cambios.append(cambio)

        cambios.extend(
            _diff_metadatos(
                orden=orden,
                cliente=cliente,
                nueva_mesa=nueva_mesa,
                detalles_entrega=detalles_entrega,
                descuento_manual=descuento_manual_orden,
            )
        )

        if (
            not cambios
            and orden.monto_total == monto_total_calculado
            and orden.descuento_promocion == descuento_promocion_orden
        ):
            return {"orden": orden, "sin_cambios": True, "cambios": []}

        # 10. Persistencia atómica: reemplazo de ítems + actualización de la orden.
        OrdenItem.all_objects.filter(orden=orden, restaurante=restaurante).delete()
        OrdenItem.objects.bulk_create([
            OrdenItem(
                restaurante=restaurante,
                orden=orden,
                plato=obj if tipo == "plato" else None,
                menu=obj if tipo == "menu" else None,
                cantidad=cantidad,
                precio_unitario=res["precio_unitario"],
                notas=notas,
            )
            for tipo, obj, cantidad, res, notas in items_resueltos
        ])

        mesa_anterior_id = orden.mesa_id
        mesa_nueva_id = nueva_mesa.id if nueva_mesa else None
        orden.cliente = cliente
        orden.mesa = nueva_mesa
        orden.tipo_servicio = nuevo_tipo_servicio
        orden.detalles_entrega = detalles_entrega
        orden.descuento = descuento_manual_orden
        orden.descuento_promocion = descuento_promocion_orden
        orden.monto_total = monto_total_calculado
        orden.editada = True
        orden.veces_editada = (orden.veces_editada or 0) + 1
        orden.ultima_edicion = timezone.now()
        orden.ultimo_cambio_resumen = cambios
        orden._skip_total_recalc = True
        orden.save(update_fields=[
            "cliente",
            "mesa",
            "tipo_servicio",
            "detalles_entrega",
            "descuento",
            "descuento_promocion",
            "monto_total",
            "editada",
            "veces_editada",
            "ultima_edicion",
            "ultimo_cambio_resumen",
        ])

        # Liberar la mesa anterior solo si quedó sin órdenes en curso.
        if mesa_anterior_id and mesa_anterior_id != mesa_nueva_id:
            mesa_anterior = Mesa.all_objects.filter(
                id=mesa_anterior_id, restaurante=restaurante
            ).first()
            if mesa_anterior is not None and mesa_anterior.estado == Mesa.ESTADO_OCUPADA:
                en_uso = Orden.all_objects.filter(
                    restaurante=restaurante,
                    estado=Orden.ESTADO_EN_CURSO,
                    mesa_id=mesa_anterior_id,
                ).exists()
                if not en_uso:
                    mesa_anterior.estado = Mesa.ESTADO_LIBRE
                    mesa_anterior.save(update_fields=["estado"])

    # 11. Fuera de la transacción: reimprimir la comanda modificada (fail-safe).
    try:
        imprimir_comanda(orden)
    except Exception as print_err:  # pragma: no cover - el adaptador ya es fail-safe
        logger.warning("No se pudo reimprimir la comanda de la orden %s: %s", orden.id, print_err)

    return {"orden": orden, "sin_cambios": False, "cambios": cambios}


def _accion_cambio(cantidad_previa: int, nueva_cantidad: int) -> str:
    """Mapea (cantidad previa, nueva) a la acción del diff de edición."""
    if cantidad_previa <= 0:
        return "agregar"
    if nueva_cantidad > cantidad_previa:
        return "aumentar"
    if nueva_cantidad > 0:
        return "reducir"
    return "quitar"


def _diff_metadatos(
    *,
    orden: Orden,
    cliente: str,
    nueva_mesa: Optional[Mesa],
    detalles_entrega: Optional[str],
    descuento_manual: Decimal,
) -> List[Dict[str, Any]]:
    """Calcula los cambios de metadatos editables (cliente, mesa, entrega, descuento)."""
    cambios: List[Dict[str, Any]] = []

    if cliente != orden.cliente:
        cambios.append({
            "accion": "cliente",
            "etiqueta": ETIQUETAS_META["cliente"],
            "anterior": orden.cliente,
            "nuevo": cliente,
            "texto": f"Cliente: {cliente}",
        })

    if orden.mesa_id != (nueva_mesa.id if nueva_mesa else None):
        anterior = orden.mesa.numero if orden.mesa else "-"
        nuevo = nueva_mesa.numero if nueva_mesa else "-"
        cambios.append({
            "accion": "mesa",
            "etiqueta": ETIQUETAS_META["mesa"],
            "mesa_id_anterior": orden.mesa_id,
            "mesa_id_nuevo": nueva_mesa.id if nueva_mesa else None,
            "anterior": anterior,
            "nuevo": nuevo,
            "texto": f"Mesa: {nuevo}",
        })

    if _texto_o_vacio(detalles_entrega) != _texto_o_vacio(orden.detalles_entrega):
        nuevo = _texto_o_vacio(detalles_entrega) or "-"
        cambios.append({
            "accion": "entrega",
            "etiqueta": ETIQUETAS_META["entrega"],
            "anterior": orden.detalles_entrega,
            "nuevo": detalles_entrega,
            "texto": f"Entrega: {nuevo}",
        })

    descuento_anterior = _cuantizar(orden.descuento or CERO)
    if descuento_anterior != descuento_manual:
        cambios.append({
            "accion": "descuento",
            "etiqueta": ETIQUETAS_META["descuento"],
            "anterior": str(descuento_anterior),
            "nuevo": str(descuento_manual),
            "texto": f"Descuento: ${descuento_manual}",
        })

    return cambios
