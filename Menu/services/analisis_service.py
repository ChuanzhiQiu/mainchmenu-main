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

from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Case, Count, DecimalField, Q, Sum, Value, When
from django.db.models.functions import Coalesce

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


def _desglose_pagos(ordenes_qs, restaurante):
    """Desglose por método de pago combinando ``Orden.tipo_pago`` y filas ``Pago``."""
    etiqueta_por_codigo = dict(Orden.PAGO_CHOICES)
    orden_canonico = {
        code: idx for idx, (code, _label) in enumerate(Orden.PAGO_CHOICES)
    }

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
            pagos_orden = pagos_por_orden.get(orden["id"], [])
            metodos_orden = {}
            for pago in pagos_orden:
                codigo = _normalizar_codigo(pago["metodo_pago"])
                monto = _q(pago["monto"] or CERO)
                if monto < CERO:
                    monto = CERO
                metodos_orden[codigo] = metodos_orden.get(codigo, CERO) + monto

            if len(metodos_orden) > 1:
                tiene_pagos_divididos = True

            objetivo = _q(orden["monto_total"] or CERO)
            suma_pagos = CERO
            for monto in metodos_orden.values():
                suma_pagos += monto
            suma_pagos = _q(suma_pagos)

            if suma_pagos > objetivo and objetivo > CERO:
                # El excedente en efectivo corresponde a vuelto entregado al
                # cliente: se absorbe primero en "Efectivo" para no distorsionar
                # los cargos no-efectivo (tarjetas, transferencias, apps).
                excedente = _q(suma_pagos - objetivo)
                efectivo = metodos_orden.get("Efectivo", CERO)
                if efectivo > CERO:
                    reduccion = min(efectivo, excedente)
                    metodos_orden["Efectivo"] = _q(efectivo - reduccion)
                    suma_pagos = _q(suma_pagos - reduccion)

            asignado = {}
            if metodos_orden and suma_pagos == objetivo:
                asignado = dict(metodos_orden)
            elif suma_pagos > CERO and objetivo > CERO:
                # Reparto proporcional con ajuste de redondeo determinista.
                ordenados = sorted(
                    metodos_orden.items(),
                    key=lambda item: _orden_canonico(item[0], Orden.PAGO_CHOICES, orden_canonico),
                )
                for codigo, monto in ordenados:
                    asignado[codigo] = _q((objetivo * monto) / suma_pagos)
                diferencia = _q(objetivo - sum(asignado.values(), CERO))
                if diferencia != CERO:
                    # Desempate determinista: mayor monto, luego orden canónico.
                    candidatos = sorted(
                        ordenados,
                        key=lambda item: (
                            -item[1],
                            _orden_canonico(item[0], Orden.PAGO_CHOICES, orden_canonico),
                        ),
                    )
                    mayor = candidatos[0][0]
                    asignado[mayor] = _q(asignado[mayor] + diferencia)
            else:
                # Sin pagos válidos o monto objetivo 0: se imputa al tipo_pago
                # de la orden (o al primer método registrado si no hay tipo_pago).
                codigo_fallback = _normalizar_codigo(orden["tipo_pago"])
                if codigo_fallback == SIN_ESPECIFICAR and metodos_orden:
                    primero = sorted(
                        metodos_orden.items(),
                        key=lambda item: _orden_canonico(item[0], Orden.PAGO_CHOICES, orden_canonico),
                    )[0]
                    codigo_fallback = primero[0]
                asignado = {codigo_fallback: objetivo}

            for codigo, monto in asignado.items():
                _acumular(codigo, 1, monto)

    total_periodo = CERO
    for fila in acumulado.values():
        total_periodo += fila["total"]
    total_periodo = _q(total_periodo)

    codigos_ordenados = sorted(
        acumulado.keys(),
        key=lambda c: _orden_canonico(c, Orden.PAGO_CHOICES, orden_canonico),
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
