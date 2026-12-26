"""
Servicio de desglose del total del período para el panel Data Análisis.

Objetivo: expresar en CLP (Decimal, ROUND_HALF_UP) cómo se compone el total
facturado de un período, garantizando que la suma de cada desglose
(métodos de pago, canales de venta y tabla diaria) cuadre al centavo con
``total_periodo_clp``.

Reglas de negocio aplicadas (ver AGENTS.md):
- Multi-tenancy estricto: todas las consultas se filtran por ``restaurante``.
- Todo monto monetario se calcula con ``Decimal`` y se cuantiza a 2 decimales
  con ``ROUND_HALF_UP``.
- El desglose por método de pago soporta tanto el campo legacy
  ``Orden.tipo_pago`` como los pagos múltiples registrados en ``Pago``
  (pago_service.registrar_pago no sobrescribe ``tipo_pago``).
"""

import calendar
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db.models import Case, Count, DecimalField, Q, Sum, Value, When
from django.db.models.functions import Coalesce, ExtractMonth, ExtractYear
from django.utils import timezone

from Menu.models import Orden, Pago

CERO = Decimal("0.00")
CIEN = Decimal("100.00")
DOS_DEC = Decimal("0.01")
SIN_ESPECIFICAR = "Sin especificar"
DIAS_SEMANA_ES = (
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
    "Domingo",
)

# Expresión monetaria reutilizable para los agregados.
_MONEDA = DecimalField(max_digits=12, decimal_places=2)

# Índice canónico de métodos de pago (se construye una sola vez por proceso).
_ORDEN_CANONICO_PAGO = {code: idx for idx, (code, _label) in enumerate(Orden.PAGO_CHOICES)}

CANALES_DELIVERY = (
    Orden.CANAL_UBER_EATS,
    Orden.CANAL_PEDIDOS_YA,
    Orden.CANAL_DELIVERY,
)
_DELIVERY_COLORES = {
    Orden.CANAL_UBER_EATS: "#10b981",
    Orden.CANAL_PEDIDOS_YA: "#fb7185",
    Orden.CANAL_DELIVERY: "#38bdf8",
}
_DELIVERY_SUBTITULOS = {
    Orden.CANAL_UBER_EATS: "Canal app integrado",
    Orden.CANAL_PEDIDOS_YA: "Canal app integrado",
    Orden.CANAL_DELIVERY: "Propio / histórico",
}

ANIO_MIN = 1990
ANIO_MAX = 2100
MESES_CORTOS_ES = ("Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic")
MESES_ES = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre")
YOY_CANAL_OPCIONES = (
    ("todos", "Todos los canales"),
    (Orden.CANAL_LOCAL, "Local / Salón"),
    ("delivery", "Delivery (todas las plataformas)"),
    (Orden.CANAL_UBER_EATS, "Uber Eats"),
    (Orden.CANAL_PEDIDOS_YA, "Pedidos Ya"),
    (Orden.CANAL_DELIVERY, "Delivery Propio"),
    (Orden.CANAL_WHATSAPP, "WhatsApp"),
)


def _q(valor):
    """Cuantiza un valor monetario a 2 decimales con redondeo half-up."""
    if valor is None:
        return CERO
    if not isinstance(valor, Decimal):
        valor = Decimal(str(valor))
    return valor.quantize(DOS_DEC, rounding=ROUND_HALF_UP)


def _pct(parte, total):
    """Porcentaje de ``parte`` sobre ``total`` (0.00 si el total no es positivo)."""
    parte = _q(parte)
    total = _q(total)
    if total <= CERO:
        return CERO
    return _q((parte * CIEN) / total)


def _ticket_promedio(total, cantidad):
    """Ticket promedio monetario; CERO si no hay cantidad."""
    if not cantidad or cantidad <= 0:
        return CERO
    return _q(_q(total) / Decimal(cantidad))


def _normalizar_codigo(raw):
    """Normaliza un código de pago/canal: ``None`` o vacío -> 'Sin especificar'."""
    return (raw or "").strip() or SIN_ESPECIFICAR


def _clamp_positivo(expr):
    """Devuelve ``expr`` si es > 0, o 0.00 en caso contrario (evita descuentos negativos)."""
    return Case(
        When(**{f"{expr}__gt": CERO}, then=expr),
        default=Value(CERO),
        output_field=_MONEDA,
    )


def desglose_vacio():
    """Estructura vacía del desglose (usada ante errores o períodos sin ventas)."""
    return {
        "total_periodo_clp": CERO,
        "total_ordenes_completadas": 0,
        "total_propinas_clp": CERO,
        "tiene_pagos_divididos": False,
        "conciliacion_descuentos": {
            "venta_bruta": CERO,
            "descuento_manual": CERO,
            "descuento_promocion": CERO,
            "total_descuentos": CERO,
            "total_neto": CERO,
            "ordenes_con_descuento_manual": 0,
            "ordenes_con_descuento_promocion": 0,
            "tasa_descuento_pct": CERO,
        },
        "desglose_pagos": [],
        "desglose_canales": [],
        "desglose_diario": [],
        "pagos_labels": [],
        "pagos_counts": [],
        "pagos_totales": [],
        "canales_labels": [],
        "canales_counts": [],
        "canales_totales": [],
    }


def _orden_canonico(codigo, choices, orden_canonico):
    """Clave de orden: canónicos según CHOICES, luego otros alfabético, 'Sin especificar' al final."""
    if codigo == SIN_ESPECIFICAR:
        return (2, 0, "")
    if codigo in orden_canonico:
        return (0, orden_canonico[codigo], "")
    return (1, 0, codigo)


def imputar_pagos_orden(monto_total, tipo_pago_legacy, pagos_orden):
    """Imputa el monto de una orden entre sus métodos de pago reales.

    Devuelve ``(asignado, es_pago_dividido)``; la suma de ``asignado`` cuadra
    con el objetivo salvo que no existan pagos válidos.
    """
    def clave(item):
        return _orden_canonico(item[0], Orden.PAGO_CHOICES, _ORDEN_CANONICO_PAGO)

    objetivo = _q(monto_total or CERO)
    if not pagos_orden:
        return {_normalizar_codigo(tipo_pago_legacy): objetivo}, False

    metodos_orden = {}
    for pago in pagos_orden:
        codigo = _normalizar_codigo(pago["metodo_pago"])
        monto = max(_q(pago["monto"] or CERO), CERO)
        metodos_orden[codigo] = metodos_orden.get(codigo, CERO) + monto
    suma_pagos = _q(sum(metodos_orden.values(), CERO))

    if suma_pagos > objetivo > CERO:
        # El excedente en efectivo es vuelto entregado al cliente: se absorbe
        # primero en "Efectivo" para no distorsionar cargos no-efectivo.
        excedente = _q(suma_pagos - objetivo)
        efectivo = metodos_orden.get("Efectivo", CERO)
        if efectivo > CERO:
            reduccion = min(efectivo, excedente)
            metodos_orden["Efectivo"] = _q(efectivo - reduccion)
            suma_pagos = _q(suma_pagos - reduccion)

    if metodos_orden and suma_pagos == objetivo and objetivo > CERO:
        asignado = dict(metodos_orden)
    elif suma_pagos > CERO and objetivo > CERO:
        ordenados = sorted(metodos_orden.items(), key=clave)
        asignado = {c: _q((objetivo * m) / suma_pagos) for c, m in ordenados}
        diferencia = _q(objetivo - sum(asignado.values(), CERO))
        if diferencia > CERO:
            # Desempate determinista: mayor monto, luego orden canónico.
            mayor = min(ordenados, key=lambda item: (-item[1], clave(item)))[0]
            asignado[mayor] = _q(asignado[mayor] + diferencia)
        elif diferencia < CERO:
            # El redondeo repartió de más: se descuenta de forma iterativa sin
            # dejar ningún método en negativo ni superar lo ya asignado.
            resto = -diferencia
            for codigo, _monto in sorted(ordenados, key=lambda item: (-item[1], clave(item))):
                deduccion = min(asignado[codigo], resto)
                asignado[codigo] = _q(asignado[codigo] - deduccion)
                resto = _q(resto - deduccion)
                if resto <= CERO:
                    break
    else:
        codigo_fallback = _normalizar_codigo(tipo_pago_legacy)
        if codigo_fallback == SIN_ESPECIFICAR and metodos_orden:
            codigo_fallback = min(metodos_orden.items(), key=clave)[0]
        asignado = {codigo_fallback: objetivo}

    if objetivo > CERO:
        positivos = {c: m for c, m in asignado.items() if m > CERO}
        if positivos:
            asignado = positivos

    return asignado, len(asignado) > 1


def _desglose_pagos(ordenes_qs, restaurante):
    """Desglose por método de pago combinando ``Orden.tipo_pago`` y filas ``Pago``."""
    etiqueta_por_codigo = dict(Orden.PAGO_CHOICES)

    # Filas de Pago del período (multi-pago). Se usa all_objects y se filtra por
    # tenant explícitamente para no depender del hilo de tenant activo.
    pagos_rows = list(
        Pago.all_objects.filter(
            restaurante=restaurante, orden__in=ordenes_qs
        ).values("orden_id", "metodo_pago", "monto", "propina")
    )

    total_propinas_clp = CERO
    pagos_por_orden = {}
    for pago in pagos_rows:
        propina = pago["propina"] or CERO
        if propina > CERO:
            total_propinas_clp += _q(propina)
        pagos_por_orden.setdefault(pago["orden_id"], []).append(pago)
    total_propinas_clp = _q(total_propinas_clp)

    ordenes_con_pago_ids = set(pagos_por_orden.keys())
    tiene_pagos_divididos = False

    # Acumulador por código de método de pago.
    acumulado = {}

    def _acumular(codigo, cantidad, total):
        fila = acumulado.setdefault(codigo, {"cantidad": 0, "total": CERO})
        fila["cantidad"] += cantidad
        fila["total"] += _q(total)

    # 1) Órdenes sin filas Pago: se usa el campo legacy Orden.tipo_pago.
    ordenes_legacy = (
        ordenes_qs.exclude(id__in=ordenes_con_pago_ids)
        if ordenes_con_pago_ids
        else ordenes_qs
    )
    filas_legacy = (
        ordenes_legacy.values("tipo_pago")
        .annotate(cantidad=Count("id"), total=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA))
    )
    for fila in filas_legacy:
        codigo = _normalizar_codigo(fila["tipo_pago"])
        _acumular(codigo, int(fila["cantidad"] or 0), fila["total"] or CERO)

    # 2) Órdenes con filas Pago: se imputa el monto objetivo de la orden entre
    #    los métodos usados, de manera que la suma cuadre exactamente.
    if ordenes_con_pago_ids:
        ordenes_pagadas = ordenes_qs.filter(id__in=ordenes_con_pago_ids).values(
            "id", "monto_total", "tipo_pago"
        )
        for orden in ordenes_pagadas:
            asignado, es_pago_dividido = imputar_pagos_orden(
                orden["monto_total"],
                orden["tipo_pago"],
                pagos_por_orden.get(orden["id"], []),
            )
            if es_pago_dividido:
                tiene_pagos_divididos = True
            for codigo, monto in asignado.items():
                _acumular(codigo, 1, monto)

    total_periodo = CERO
    for fila in acumulado.values():
        total_periodo += fila["total"]
    total_periodo = _q(total_periodo)

    codigos_ordenados = sorted(
        acumulado.keys(),
        key=lambda c: _orden_canonico(c, Orden.PAGO_CHOICES, _ORDEN_CANONICO_PAGO),
    )

    desglose = []
    for codigo in codigos_ordenados:
        fila = acumulado[codigo]
        cantidad = int(fila["cantidad"])
        total = _q(fila["total"])
        if cantidad <= 0 and total == CERO:
            continue
        desglose.append({
            "codigo": codigo,
            "label": etiqueta_por_codigo.get(codigo, codigo),
            "cantidad": cantidad,
            "total": total,
            "porcentaje": _pct(total, total_periodo),
            "ticket_promedio": _ticket_promedio(total, cantidad),
        })

    return desglose, total_propinas_clp, tiene_pagos_divididos


def _desglose_canales(ordenes_qs):
    """Desglose por canal de venta del período."""
    etiqueta_por_codigo = dict(Orden.CANAL_CHOICES)
    orden_canonico = {
        code: idx for idx, (code, _label) in enumerate(Orden.CANAL_CHOICES)
    }

    filas = (
        ordenes_qs.values("canal_venta")
        .annotate(cantidad=Count("id"), total=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA))
    )

    acumulado = {}
    for fila in filas:
        codigo = _normalizar_codigo(fila["canal_venta"])
        registro = acumulado.setdefault(codigo, {"cantidad": 0, "total": CERO})
        registro["cantidad"] += int(fila["cantidad"] or 0)
        registro["total"] += _q(fila["total"] or CERO)

    total_periodo = CERO
    for fila in acumulado.values():
        total_periodo += fila["total"]
    total_periodo = _q(total_periodo)

    codigos_ordenados = sorted(
        acumulado.keys(),
        key=lambda c: _orden_canonico(c, Orden.CANAL_CHOICES, orden_canonico),
    )

    desglose = []
    for codigo in codigos_ordenados:
        fila = acumulado[codigo]
        cantidad = int(fila["cantidad"])
        total = _q(fila["total"])
        if cantidad <= 0 and total == CERO:
            continue
        desglose.append({
            "codigo": codigo,
            "label": etiqueta_por_codigo.get(codigo, codigo),
            "cantidad": cantidad,
            "total": total,
            "porcentaje": _pct(total, total_periodo),
            "ticket_promedio": _ticket_promedio(total, cantidad),
        })
    return desglose


def _desglose_diario(ordenes_qs):
    """Desglose diario (más reciente primero) con bruto, descuentos y neto."""
    filas = (
        ordenes_qs.values("fecha")
        .annotate(
            cantidad=Count("id"),
            total=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA),
            desc_manual=Coalesce(Sum(_clamp_positivo("descuento")), CERO, output_field=_MONEDA),
            desc_promo=Coalesce(
                Sum(_clamp_positivo("descuento_promocion")), CERO, output_field=_MONEDA
            ),
        )
        .order_by("-fecha")
    )

    total_periodo = CERO
    for fila in filas:
        total_periodo += _q(fila["total"] or CERO)
    total_periodo = _q(total_periodo)

    desglose = []
    for fila in filas:
        fecha = fila["fecha"]
        cantidad = int(fila["cantidad"] or 0)
        total = _q(fila["total"] or CERO)
        desc_manual = _q(fila["desc_manual"] or CERO)
        desc_promo = _q(fila["desc_promo"] or CERO)
        descuentos = _q(desc_manual + desc_promo)
        venta_bruta = _q(total + descuentos)
        desglose.append({
            "fecha": fecha,
            "fecha_iso": fecha.strftime("%Y-%m-%d"),
            "fecha_display": fecha.strftime("%d/%m/%Y"),
            "dia_semana": DIAS_SEMANA_ES[fecha.weekday()],
            "cantidad": cantidad,
            "venta_bruta": venta_bruta,
            "descuentos": descuentos,
            "total": total,
            "ticket_promedio": _ticket_promedio(total, cantidad),
            "porcentaje": _pct(total, total_periodo),
        })
    return desglose


def _tiempo_orden_local(fecha_completada, fecha_seleccionada, hora):
    """Devuelve ``(sort_dt, hora_str)`` comparable para ordenar órdenes del día."""
    tz = timezone.get_current_timezone()
    if fecha_completada is not None:
        dt_local = fecha_completada
        if timezone.is_aware(dt_local):
            dt_local = timezone.localtime(dt_local)
            if not settings.USE_TZ:
                dt_local = dt_local.replace(tzinfo=None)
        elif settings.USE_TZ:
            dt_local = timezone.make_aware(dt_local, tz)
        return dt_local, dt_local.strftime("%H:%M")

    dt_local = datetime.combine(fecha_seleccionada, hora if hora is not None else time.min)
    if settings.USE_TZ:
        dt_local = timezone.make_aware(dt_local, tz)
    return dt_local, dt_local.strftime("%H:%M") if hora is not None else "--:--"


def construir_resumen_dia_pagos(restaurante, fecha_seleccionada):
    """Desglose del día por método de pago con detalle de órdenes.

    Concilia ``Orden.tipo_pago`` y filas ``Pago`` vía ``imputar_pagos_orden``,
    con aislamiento estricto por ``restaurante``.
    """
    if not restaurante:
        return {
            "desglose_pagos": [],
            "total_dia": CERO,
            "cantidad_total": 0,
            "tiene_pagos_divididos": False,
        }

    # all_objects + filtro explícito de tenant: inmune al tenant ambiental.
    ordenes_rows = list(
        Orden.all_objects.filter(
            restaurante=restaurante,
            fecha=fecha_seleccionada,
            estado=Orden.ESTADO_COMPLETADA,
        ).values(
            "id", "hora", "fecha_completada", "cliente", "canal_venta",
            "tipo_pago", "monto_total", "descuento", "descuento_promocion",
        )
    )
    if not ordenes_rows:
        return {
            "desglose_pagos": [],
            "total_dia": CERO,
            "cantidad_total": 0,
            "tiene_pagos_divididos": False,
        }

    orden_ids = [orden["id"] for orden in ordenes_rows]
    pagos_rows = list(
        Pago.all_objects.filter(restaurante=restaurante, orden_id__in=orden_ids).values(
            "orden_id", "metodo_pago", "monto"
        )
    )

    pagos_por_orden = {}
    for pago in pagos_rows:
        pagos_por_orden.setdefault(pago["orden_id"], []).append(pago)

    etiqueta_canal = dict(Orden.CANAL_CHOICES)

    agrupado = {}
    tiene_pagos_divididos = False
    for orden in ordenes_rows:
        sort_dt, hora_str = _tiempo_orden_local(
            orden["fecha_completada"], fecha_seleccionada, orden["hora"]
        )
        cliente = (orden["cliente"] or "").strip() or "Sin nombre"
        canal_raw = (orden["canal_venta"] or "").strip()
        es_local = not canal_raw or canal_raw == Orden.CANAL_LOCAL
        canal = None if es_local else etiqueta_canal.get(canal_raw, canal_raw)
        descuento_total = _q(
            max(_q(orden["descuento"]), CERO)
            + max(_q(orden["descuento_promocion"]), CERO)
        )
        monto_orden_total = _q(orden["monto_total"])
        asignado, es_pago_dividido = imputar_pagos_orden(
            monto_orden_total,
            orden["tipo_pago"],
            pagos_por_orden.get(orden["id"], []),
        )
        if es_pago_dividido:
            tiene_pagos_divididos = True
        for codigo, monto_asignado in asignado.items():
            detalle = {
                "id": orden["id"],
                "hora": hora_str,
                "cliente": cliente,
                "canal": canal,
                "monto": _q(monto_asignado),
                "monto_orden_total": monto_orden_total,
                "descuento_total": descuento_total,
                "tiene_descuento": descuento_total > CERO,
                "es_pago_dividido": es_pago_dividido,
            }
            agrupado.setdefault(codigo, []).append((sort_dt, orden["id"], detalle))

    codigos_ordenados = sorted(
        agrupado.keys(),
        key=lambda codigo: _orden_canonico(
            codigo, Orden.PAGO_CHOICES, _ORDEN_CANONICO_PAGO
        ),
    )

    desglose_pagos = []
    for codigo in codigos_ordenados:
        entradas = sorted(
            agrupado[codigo], key=lambda entrada: (entrada[0], entrada[1])
        )
        ordenes = [entrada[2] for entrada in entradas]
        total = _q(sum((o["monto"] for o in ordenes), CERO))
        desglose_pagos.append(
            {"tipo_pago": codigo, "cantidad": len(ordenes), "total": total, "ordenes": ordenes}
        )

    total_dia = _q(sum((fila["total"] for fila in desglose_pagos), CERO))
    return {
        "desglose_pagos": desglose_pagos,
        "total_dia": total_dia,
        "cantidad_total": len(ordenes_rows),
        "tiene_pagos_divididos": tiene_pagos_divididos,
    }


def construir_desglose_periodo(ordenes_completadas, restaurante):
    """Construye el desglose monetario completo del período para un restaurante.

    :param ordenes_completadas: queryset de órdenes del período (se re-filtra de
        forma defensiva por tenant y estado Completada).
    :param restaurante: instancia de ``Menu_restaurante`` en contexto.
    :return: dict con la estructura definida en ``desglose_vacio()``.
    """
    ordenes_qs = ordenes_completadas.filter(
        restaurante=restaurante, estado=Orden.ESTADO_COMPLETADA
    )

    # 1) Totales y conciliación de descuentos (un solo agregado SQL).
    agregado = ordenes_qs.aggregate(
        total_ordenes=Count("id"),
        total_neto=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA),
        desc_manual=Coalesce(Sum(_clamp_positivo("descuento")), CERO, output_field=_MONEDA),
        desc_promo=Coalesce(
            Sum(_clamp_positivo("descuento_promocion")), CERO, output_field=_MONEDA
        ),
        ordenes_desc_manual=Count("id", filter=Q(descuento__gt=CERO)),
        ordenes_desc_promo=Count("id", filter=Q(descuento_promocion__gt=CERO)),
    )

    total_periodo_clp = _q(agregado["total_neto"])
    total_ordenes = int(agregado["total_ordenes"] or 0)
    descuento_manual_clp = _q(agregado["desc_manual"])
    descuento_promocion_clp = _q(agregado["desc_promo"])
    ordenes_con_descuento_manual = int(agregado["ordenes_desc_manual"] or 0)
    ordenes_con_descuento_promocion = int(agregado["ordenes_desc_promo"] or 0)

    total_descuentos_clp = _q(descuento_manual_clp + descuento_promocion_clp)
    venta_bruta_clp = _q(total_periodo_clp + total_descuentos_clp)

    conciliacion = {
        "venta_bruta": venta_bruta_clp,
        "descuento_manual": descuento_manual_clp,
        "descuento_promocion": descuento_promocion_clp,
        "total_descuentos": total_descuentos_clp,
        "total_neto": total_periodo_clp,
        "ordenes_con_descuento_manual": ordenes_con_descuento_manual,
        "ordenes_con_descuento_promocion": ordenes_con_descuento_promocion,
        "tasa_descuento_pct": _pct(total_descuentos_clp, venta_bruta_clp),
    }

    # 2) Desgloses por método de pago, canal y día.
    desglose_pagos, total_propinas_clp, tiene_pagos_divididos = _desglose_pagos(
        ordenes_qs, restaurante
    )
    desglose_canales = _desglose_canales(ordenes_qs)
    desglose_diario = _desglose_diario(ordenes_qs)

    return {
        "total_periodo_clp": total_periodo_clp,
        "total_ordenes_completadas": total_ordenes,
        "total_propinas_clp": total_propinas_clp,
        "tiene_pagos_divididos": tiene_pagos_divididos,
        "conciliacion_descuentos": conciliacion,
        "desglose_pagos": desglose_pagos,
        "desglose_canales": desglose_canales,
        "desglose_diario": desglose_diario,
        "pagos_labels": [r["label"] for r in desglose_pagos],
        "pagos_counts": [r["cantidad"] for r in desglose_pagos],
        "pagos_totales": [float(r["total"]) for r in desglose_pagos],
        "canales_labels": [r["label"] for r in desglose_canales],
        "canales_counts": [r["cantidad"] for r in desglose_canales],
        "canales_totales": [float(r["total"]) for r in desglose_canales],
    }


def _armar_evolucion_delivery(fechas, totales_por_canal, pedidos_por_canal):
    """Construye la estructura de evolución diaria de delivery por plataforma."""
    labels = [f.strftime("%Y-%m-%d") for f in fechas]
    etiquetas = dict(Orden.CANAL_CHOICES)
    totales_diarios_dec = [CERO for _ in fechas]
    pedidos_diarios = [0 for _ in fechas]
    por_canal = {}
    series = []
    total_delivery_dec = CERO
    total_delivery_pedidos = 0

    for codigo in CANALES_DELIVERY:
        mapa_tot = totales_por_canal.get(codigo, {})
        mapa_ped = pedidos_por_canal.get(codigo, {})
        totales_dec = [_q(mapa_tot.get(f, CERO)) for f in fechas]
        pedidos = [int(mapa_ped.get(f, 0)) for f in fechas]
        total_periodo = _q(sum(totales_dec, CERO))
        total_pedidos = sum(pedidos)
        total_delivery_dec += total_periodo
        total_delivery_pedidos += total_pedidos
        for i in range(len(fechas)):
            totales_diarios_dec[i] += totales_dec[i]
            pedidos_diarios[i] += pedidos[i]
        label = etiquetas.get(codigo, codigo)
        color = _DELIVERY_COLORES[codigo]
        por_canal[codigo] = {
            "codigo": codigo,
            "label": label,
            "subtitulo": _DELIVERY_SUBTITULOS[codigo],
            "color": color,
            "total": total_periodo,
            "pedidos": total_pedidos,
            "porcentaje": CERO,
            "ticket_promedio": _ticket_promedio(total_periodo, total_pedidos),
        }
        series.append(
            {
                "codigo": codigo,
                "label": label,
                "color": color,
                "totales": [float(v) for v in totales_dec],
                "pedidos": pedidos,
                "total_periodo": float(total_periodo),
                "total_pedidos": total_pedidos,
            }
        )

    total_delivery_dec = _q(total_delivery_dec)
    for codigo in CANALES_DELIVERY:
        por_canal[codigo]["porcentaje"] = _pct(
            por_canal[codigo]["total"], total_delivery_dec
        )
    resumen = [por_canal[c] for c in CANALES_DELIVERY]
    return {
        "labels": labels,
        "totales_diarios": [float(v) for v in totales_diarios_dec],
        "pedidos_diarios": pedidos_diarios,
        "total_delivery_clp": total_delivery_dec,
        "total_delivery_pedidos": total_delivery_pedidos,
        "por_canal": por_canal,
        "resumen_plataformas": resumen,
        "payload_json": {
            "labels": labels,
            "total": {
                "label": "Total Delivery",
                "color": "#a855f7",
                "totales": [float(v) for v in totales_diarios_dec],
                "pedidos": pedidos_diarios,
            },
            "series": series,
        },
    }


def evolucion_delivery_vacia():
    """Estructura vacía de evolución de delivery con las 3 plataformas canónicas."""
    return _armar_evolucion_delivery([], {}, {})


def construir_evolucion_delivery(ordenes_completadas, restaurante):
    """Evolución diaria de delivery por plataforma (una sola consulta SQL)."""
    if restaurante is None:
        return evolucion_delivery_vacia()
    ordenes_qs = ordenes_completadas.filter(
        restaurante=restaurante,
        estado=Orden.ESTADO_COMPLETADA,
        canal_venta__in=CANALES_DELIVERY,
    )
    filas = list(
        ordenes_qs.values("fecha", "canal_venta")
        .annotate(
            pedidos=Count("id"),
            total=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA),
        )
        .order_by("fecha")
    )
    fechas = sorted({fila["fecha"] for fila in filas if fila["fecha"] is not None})
    totales_por_canal = {}
    pedidos_por_canal = {}
    for fila in filas:
        fecha = fila["fecha"]
        if fecha is None:
            continue
        codigo = fila["canal_venta"]
        totales_por_canal.setdefault(codigo, {})[fecha] = _q(fila["total"])
        pedidos_por_canal.setdefault(codigo, {})[fecha] = int(fila["pedidos"] or 0)
    return _armar_evolucion_delivery(fechas, totales_por_canal, pedidos_por_canal)


def _parse_anio(raw, default):
    """Parsea un año válido en [ANIO_MIN, ANIO_MAX]; ante entradas raras usa default."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if ANIO_MIN <= raw <= ANIO_MAX else default
    if isinstance(raw, str):
        texto = raw.strip()
        if texto.isascii() and texto.isdigit():
            valor = int(texto)
            return valor if ANIO_MIN <= valor <= ANIO_MAX else default
    return default


def _normalizar_canal_yoy(raw):
    codigo = raw.strip() if isinstance(raw, str) else ""
    return codigo if codigo in dict(YOY_CANAL_OPCIONES) else "todos"


def _fecha_corte_anual(anio, hoy):
    return date(anio, hoy.month, min(hoy.day, calendar.monthrange(anio, hoy.month)[1]))


def _variacion_decimal(valor_a, valor_b):
    a, b = _q(valor_a), _q(valor_b)
    dif = _q(b - a)
    pct = _q(((b - a) * CIEN) / a) if a > CERO else None
    return {"diferencia": dif, "porcentaje": pct, "tendencia": "up" if dif > CERO else ("down" if dif < CERO else "flat")}


def _variacion_entera(valor_a, valor_b):
    a, b = int(valor_a or 0), int(valor_b or 0)
    dif = b - a
    pct = _q((Decimal(dif) * CIEN) / Decimal(a)) if a > 0 else None
    return {"diferencia": dif, "porcentaje": pct, "tendencia": "up" if dif > 0 else ("down" if dif < 0 else "flat")}


def _es_mes_futuro(anio, mes, hoy):
    return (anio > hoy.year) or (anio == hoy.year and mes > hoy.month)


def _armar_comparativa_anual(
    yr_a, yr_b, mismo_anio, anios_con_datos, anios_opciones, canal_cod, datos, ytd, hoy
):
    meses = []
    serie_mensual = {"clp": {"a": [], "b": []}, "pedidos": {"a": [], "b": []}, "ticket": {"a": [], "b": []}}
    serie_acumulado = {"clp": {"a": [], "b": []}, "pedidos": {"a": [], "b": []}, "ticket": {"a": [], "b": []}}
    acum_total_a = acum_total_b = CERO
    acum_ped_a = acum_ped_b = 0
    for indice, mes in enumerate(range(1, 13)):
        ped_a, tot_a = datos.get((yr_a, mes), (0, CERO))
        ped_b, tot_b = datos.get((yr_b, mes), (0, CERO))
        futuro_a = _es_mes_futuro(yr_a, mes, hoy) and ped_a == 0 and tot_a == CERO
        futuro_b = _es_mes_futuro(yr_b, mes, hoy) and ped_b == 0 and tot_b == CERO
        ticket_a = _ticket_promedio(tot_a, ped_a)
        ticket_b = _ticket_promedio(tot_b, ped_b)
        var_mes = None if (futuro_a or futuro_b) else _variacion_decimal(tot_a, tot_b)
        if not futuro_a:
            acum_total_a += tot_a
            acum_ped_a += ped_a
        if not futuro_b:
            acum_total_b += tot_b
            acum_ped_b += ped_b
        acum_ticket_a = _ticket_promedio(acum_total_a, acum_ped_a)
        acum_ticket_b = _ticket_promedio(acum_total_b, acum_ped_b)
        valores_mes = {"clp": (tot_a, tot_b), "pedidos": (ped_a, ped_b), "ticket": (ticket_a, ticket_b)}
        valores_acum = {
            "clp": (acum_total_a, acum_total_b),
            "pedidos": (acum_ped_a, acum_ped_b),
            "ticket": (acum_ticket_a, acum_ticket_b),
        }
        for clave, (va, vb) in valores_mes.items():
            serie_mensual[clave]["a"].append(None if futuro_a else (int(va) if clave == "pedidos" else float(va)))
            serie_mensual[clave]["b"].append(None if futuro_b else (int(vb) if clave == "pedidos" else float(vb)))
        for clave, (va, vb) in valores_acum.items():
            serie_acumulado[clave]["a"].append(None if futuro_a else (int(va) if clave == "pedidos" else float(va)))
            serie_acumulado[clave]["b"].append(None if futuro_b else (int(vb) if clave == "pedidos" else float(vb)))
        meses.append({
            "mes": mes, "corto": MESES_CORTOS_ES[indice], "nombre": MESES_ES[indice],
            "total_a": tot_a, "pedidos_a": ped_a, "ticket_a": ticket_a,
            "futuro_a": futuro_a, "en_curso_a": yr_a == hoy.year and mes == hoy.month,
            "total_b": tot_b, "pedidos_b": ped_b, "ticket_b": ticket_b,
            "futuro_b": futuro_b, "en_curso_b": yr_b == hoy.year and mes == hoy.month,
            "variacion": var_mes,
        })

    total_a = _q(sum((fila["total_a"] for fila in meses), CERO))
    pedidos_a = int(sum(fila["pedidos_a"] for fila in meses))
    total_b = _q(sum((fila["total_b"] for fila in meses), CERO))
    pedidos_b = int(sum(fila["pedidos_b"] for fila in meses))
    resumen_a = {
        "anio": yr_a, "total": total_a, "pedidos": pedidos_a,
        "ticket_promedio": _ticket_promedio(total_a, pedidos_a),
        "meses_con_venta": sum(1 for f in meses if f["total_a"] > CERO),
        "es_en_curso": yr_a == hoy.year,
    }
    resumen_b = {
        "anio": yr_b, "total": total_b, "pedidos": pedidos_b,
        "ticket_promedio": _ticket_promedio(total_b, pedidos_b),
        "meses_con_venta": sum(1 for f in meses if f["total_b"] > CERO),
        "es_en_curso": yr_b == hoy.year,
    }
    filas_b = [f for f in meses if f["total_b"] > CERO]
    mejor_mes_b = max(filas_b, key=lambda f: f["total_b"]) if filas_b else None
    canal_label = dict(YOY_CANAL_OPCIONES)[canal_cod]
    return {
        "anio_a": yr_a, "anio_b": yr_b, "mismo_anio": mismo_anio,
        "anios_con_datos": anios_con_datos, "anios_opciones": anios_opciones,
        "canal": canal_cod, "canal_label": canal_label,
        "canales_opciones": list(YOY_CANAL_OPCIONES),
        "tiene_datos": (pedidos_a > 0 or pedidos_b > 0),
        "solo_un_anio": (len(anios_con_datos) == 1),
        "resumen_a": resumen_a, "resumen_b": resumen_b,
        "variacion_total": _variacion_decimal(total_a, total_b),
        "variacion_pedidos": _variacion_entera(pedidos_a, pedidos_b),
        "variacion_ticket": _variacion_decimal(resumen_a["ticket_promedio"], resumen_b["ticket_promedio"]),
        "ytd": ytd, "mejor_mes_b": mejor_mes_b, "meses": meses,
        "payload_json": {
            "anio_a": yr_a, "anio_b": yr_b, "canal_label": canal_label,
            "labels": list(MESES_CORTOS_ES), "meses_largos": list(MESES_ES),
            "mensual": serie_mensual, "acumulado": serie_acumulado,
        },
    }


def comparativa_anual_vacia(anio_a=None, anio_b=None, canal="todos", hoy=None):
    hoy = hoy or timezone.localdate()
    canal_cod = _normalizar_canal_yoy(canal)
    yr_b = _parse_anio(anio_b, hoy.year)
    yr_a = _parse_anio(anio_a, max(ANIO_MIN, yr_b - 1))
    return _armar_comparativa_anual(
        yr_a=yr_a, yr_b=yr_b, mismo_anio=(yr_a == yr_b), anios_con_datos=[], anios_opciones=sorted({yr_a, yr_b}, reverse=True),
        canal_cod=canal_cod, datos={}, ytd={"activo": False}, hoy=hoy,
    )


def construir_comparativa_anual(restaurante, anio_a=None, anio_b=None, canal="todos", hoy=None):
    hoy = hoy or timezone.localdate()
    canal_cod = _normalizar_canal_yoy(canal)
    if restaurante is None:
        return comparativa_anual_vacia(anio_a=anio_a, anio_b=anio_b, canal=canal_cod, hoy=hoy)
    base_qs = Orden.all_objects.filter(restaurante=restaurante, estado=Orden.ESTADO_COMPLETADA)
    anios_con_datos = [d.year for d in base_qs.dates("fecha", "year", order="DESC") if d is not None]
    default_b = anios_con_datos[0] if anios_con_datos else hoy.year
    default_a = anios_con_datos[1] if len(anios_con_datos) >= 2 else max(ANIO_MIN, default_b - 1)
    yr_a = _parse_anio(anio_a, default_a)
    yr_b = _parse_anio(anio_b, default_b)
    mismo_anio = yr_a == yr_b
    candidatos = list(anios_con_datos) + [yr_a, yr_b, default_a, default_b]
    anios_opciones = sorted({y for y in candidatos if ANIO_MIN <= y <= ANIO_MAX}, reverse=True)
    rango_q = Q(fecha__range=(date(yr_a, 1, 1), date(yr_a, 12, 31)))
    if not mismo_anio:
        rango_q |= Q(fecha__range=(date(yr_b, 1, 1), date(yr_b, 12, 31)))
    qs = base_qs.filter(rango_q)
    if canal_cod == "delivery":
        qs = qs.filter(canal_venta__in=CANALES_DELIVERY)
    elif canal_cod != "todos":
        qs = qs.filter(canal_venta=canal_cod)
    filas = (qs.annotate(anio=ExtractYear("fecha"), mes=ExtractMonth("fecha")).values("anio", "mes")
             .annotate(pedidos=Count("id"), total=Coalesce(Sum("monto_total"), CERO, output_field=_MONEDA)))
    datos = {}
    for fila in filas:
        if fila["anio"] is None or fila["mes"] is None:
            continue
        datos[(int(fila["anio"]), int(fila["mes"]))] = (int(fila["pedidos"] or 0), _q(fila["total"]))
    if (yr_a == hoy.year or yr_b == hoy.year) and not mismo_anio:
        corte_a = _fecha_corte_anual(yr_a, hoy)
        corte_b = _fecha_corte_anual(yr_b, hoy)
        agg = qs.aggregate(
            total_a=Coalesce(Sum("monto_total", filter=Q(fecha__range=(date(yr_a, 1, 1), corte_a))), CERO, output_field=_MONEDA),
            pedidos_a=Count("id", filter=Q(fecha__range=(date(yr_a, 1, 1), corte_a))),
            total_b=Coalesce(Sum("monto_total", filter=Q(fecha__range=(date(yr_b, 1, 1), corte_b))), CERO, output_field=_MONEDA),
            pedidos_b=Count("id", filter=Q(fecha__range=(date(yr_b, 1, 1), corte_b))),
        )
        total_a_ytd, pedidos_a_ytd = _q(agg["total_a"]), int(agg["pedidos_a"] or 0)
        total_b_ytd, pedidos_b_ytd = _q(agg["total_b"]), int(agg["pedidos_b"] or 0)
        ytd = {"activo": True, "corte_display": hoy.strftime("%d/%m"), "total_a": total_a_ytd, "pedidos_a": pedidos_a_ytd,
               "total_b": total_b_ytd, "pedidos_b": pedidos_b_ytd,
               "variacion_total": _variacion_decimal(total_a_ytd, total_b_ytd), "variacion_pedidos": _variacion_entera(pedidos_a_ytd, pedidos_b_ytd)}
    else:
        ytd = {"activo": False}
    return _armar_comparativa_anual(
        yr_a=yr_a, yr_b=yr_b, mismo_anio=mismo_anio, anios_con_datos=anios_con_datos, anios_opciones=anios_opciones,
        canal_cod=canal_cod, datos=datos, ytd=ytd, hoy=hoy,
    )
