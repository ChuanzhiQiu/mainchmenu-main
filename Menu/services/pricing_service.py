"""
Motor de precios, promociones por canal y serialización de price tiers para el POS.

Reglas de la casa:
- Aritmética exclusivamente ``Decimal`` con ``ROUND_HALF_UP`` (jamás ``float``).
- Toda consulta de price tiers está acotada al ``restaurante`` en contexto
  (multi-tenancy estricto, ver AGENTS.md §2 y §7).
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from Menu.models import (
    PROMO_2X1,
    PROMO_CHOICES,
    PROMO_DESCUENTO_PCT,
    PROMO_NINGUNA,
    PROMO_PRECIO_FIJO,
    MenuPrecioCanal,
    PlatoPrecioCanal,
)

ZERO = Decimal('0.00')
TWO_PLACES = Decimal('0.01')
CIEN = Decimal('100')
TIPOS_PROMOCION_VALIDOS = frozenset(choice[0] for choice in PROMO_CHOICES)


def _a_decimal(valor, por_defecto=None):
    """Convierte ``valor`` a ``Decimal`` sin pasar nunca por ``float``."""
    if valor is None or valor == '':
        return por_defecto
    if isinstance(valor, Decimal):
        return valor
    try:
        return Decimal(str(valor))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("El monto debe ser un número decimal válido.")


def _cuantizar(valor: Decimal) -> Decimal:
    return valor.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _formatear_monto(valor: Decimal) -> str:
    """Formatea un Decimal con separador de miles chileno y sin decimales inútiles."""
    texto = format(_cuantizar(valor), 'f')
    if '.' in texto:
        entero, decimales = texto.split('.')
    else:
        entero, decimales = texto, '00'
    signo = '-' if entero.startswith('-') else ''
    entero = entero.lstrip('-')
    grupos = []
    while len(entero) > 3:
        grupos.insert(0, entero[-3:])
        entero = entero[:-3]
    grupos.insert(0, entero)
    miles = '.'.join(grupos)
    if decimales == '00':
        return f"{signo}{miles}"
    return f"{signo}{miles},{decimales}"


def calcular_descuento_promocion(
    precio_unitario: Decimal,
    cantidad: int,
    tipo_promocion: str,
    valor_promocion: Optional[Decimal] = None,
) -> Decimal:
    """
    Calcula el descuento monetario (en $) de una promoción para una línea de venta.

    Reglas:
    - ``2X1``: se regala la mitad de las unidades (qty 1->0, 2->1x, 3->1x, 4->2x).
    - ``DESCUENTO_PCT``: porcentaje sobre el bruto, acotado a ``[0, 100]``.
    - ``PRECIO_PROMO``: diferencia entre precio de canal y precio promocional.
    - Resultado siempre acotado a ``[0, precio_unitario * cantidad]``.
    """
    precio = _cuantizar(_a_decimal(precio_unitario, ZERO))
    try:
        cantidad_int = int(cantidad)
    except (TypeError, ValueError):
        cantidad_int = 0

    if cantidad_int <= 0 or precio <= 0:
        return ZERO

    bruto = _cuantizar(precio * Decimal(cantidad_int))
    tipo = tipo_promocion or PROMO_NINGUNA
    descuento = ZERO

    if tipo == PROMO_NINGUNA or tipo not in TIPOS_PROMOCION_VALIDOS:
        return ZERO

    if tipo == PROMO_2X1:
        unidades_gratis = cantidad_int // 2
        descuento = _cuantizar(precio * Decimal(unidades_gratis))

    elif tipo == PROMO_DESCUENTO_PCT:
        pct = _a_decimal(valor_promocion, None)
        if pct is None:
            return ZERO
        if pct < ZERO:
            pct = ZERO
        elif pct > CIEN:
            pct = CIEN
        descuento = _cuantizar(bruto * pct / CIEN)

    elif tipo == PROMO_PRECIO_FIJO:
        valor = _a_decimal(valor_promocion, None)
        if valor is not None and ZERO <= valor < precio:
            descuento = _cuantizar((precio - valor) * Decimal(cantidad_int))

    if descuento < ZERO:
        descuento = ZERO
    elif descuento > bruto:
        descuento = bruto

    return _cuantizar(descuento)


def etiqueta_promocion(
    tipo_promocion: str,
    valor_promocion: Optional[Decimal] = None,
) -> str:
    """Devuelve la etiqueta corta visible en el POS para una promoción."""
    tipo = tipo_promocion or PROMO_NINGUNA
    if tipo == PROMO_2X1:
        return '2x1'
    if tipo == PROMO_DESCUENTO_PCT:
        pct = _a_decimal(valor_promocion, None)
        if pct is None:
            return ''
        texto = format(_cuantizar(pct), 'f')
        if texto.endswith('.00'):
            texto = texto[:-3]
        return f"-{texto}%"
    if tipo == PROMO_PRECIO_FIJO:
        valor = _a_decimal(valor_promocion, None)
        if valor is None:
            return ''
        return f"Promo ${_formatear_monto(valor)}"
    return ''


def resolver_precio_y_promo_item(
    precio_base: Decimal,
    cantidad: int,
    tier: Any = None,
) -> Dict[str, Any]:
    """
    Resuelve precio unitario, promoción aplicable y totales de una línea de venta.

    Si el ``tier`` (``PlatoPrecioCanal`` / ``MenuPrecioCanal``) está disponible y
    tiene precio mayor que cero, manda su precio y su promoción; en caso
    contrario se usa ``precio_base`` sin promoción.
    """
    base = _cuantizar(_a_decimal(precio_base, ZERO))
    tipo_promo = PROMO_NINGUNA
    valor_promo = None

    precio_tier = _a_decimal(getattr(tier, 'precio', None), None) if tier is not None else None
    if tier is not None and getattr(tier, 'disponible', False) and precio_tier is not None and precio_tier > 0:
        precio_unitario = _cuantizar(precio_tier)
        tipo_promo = getattr(tier, 'tipo_promocion', None) or PROMO_NINGUNA
        valor_promo = getattr(tier, 'valor_promocion', None)
    else:
        precio_unitario = base

    try:
        cantidad_int = int(cantidad)
    except (TypeError, ValueError):
        cantidad_int = 0
    if cantidad_int <= 0:
        cantidad_int = 0

    subtotal_bruto = _cuantizar(precio_unitario * Decimal(cantidad_int))
    descuento = calcular_descuento_promocion(
        precio_unitario, cantidad_int, tipo_promo, valor_promo
    )
    subtotal_neto = _cuantizar(subtotal_bruto - descuento)

    return {
        'precio_unitario': precio_unitario,
        'cantidad': cantidad_int,
        'subtotal_bruto': subtotal_bruto,
        'descuento_promocion': descuento,
        'subtotal_neto': subtotal_neto,
        'tipo_promocion': tipo_promo,
        'valor_promocion': valor_promo,
        'etiqueta_promocion': etiqueta_promocion(tipo_promo, valor_promo),
    }


def _serializar_tier(tier) -> Dict[str, Any]:
    return {
        'precio': format(_cuantizar(tier.precio), 'f'),
        'disponible': bool(tier.disponible),
        'tipo_promocion': tier.tipo_promocion or PROMO_NINGUNA,
        'valor_promocion': (
            format(_cuantizar(tier.valor_promocion), 'f')
            if tier.valor_promocion is not None
            else None
        ),
        'etiqueta_promocion': etiqueta_promocion(tier.tipo_promocion, tier.valor_promocion),
    }


def serializar_precios_canales_pos(restaurante) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    Mapa JSON de precios por canal para el POS (platos y menús del tenant).

    Usa exactamente dos consultas en bloque (una por modelo) para evitar N+1.
    Los precios de otros restaurantes nunca aparecen en el resultado.
    """
    restaurante_id = getattr(restaurante, 'pk', restaurante)
    resultado = {'plato': {}, 'menu': {}}
    if not restaurante_id:
        return resultado

    # ``PlatoPrecioCanal`` conserva el manager por defecto (sin scoping de contexto),
    # mientras que ``MenuPrecioCanal`` usa ``all_objects`` para saltar el TenantManager.
    tiers_plato: List[PlatoPrecioCanal] = list(
        PlatoPrecioCanal.objects.filter(restaurante_id=restaurante_id)
    )
    tiers_menu: List[MenuPrecioCanal] = list(
        MenuPrecioCanal.all_objects.filter(restaurante_id=restaurante_id)
    )

    for tier in tiers_plato:
        resultado['plato'].setdefault(str(tier.plato_id), {})[tier.canal] = _serializar_tier(tier)

    for tier in tiers_menu:
        resultado['menu'].setdefault(str(tier.menu_id), {})[tier.canal] = _serializar_tier(tier)

    return resultado


def validar_promocion_campos(
    precio: Decimal,
    tipo_promocion: str,
    valor_promocion_raw,
):
    """
    Validador estricto compartido por vistas CRUD y ``clean()`` de modelos.

    Devuelve el ``valor_promocion`` normalizado (``Decimal`` o ``None``) y lanza
    ``ValueError`` con mensaje en español cuando la combinación es inválida.
    """
    tipo = tipo_promocion or PROMO_NINGUNA
    if tipo not in TIPOS_PROMOCION_VALIDOS:
        raise ValueError(
            "Tipo de promoción inválido. Opciones permitidas: "
            + ", ".join(sorted(TIPOS_PROMOCION_VALIDOS))
            + "."
        )

    if tipo in (PROMO_NINGUNA, PROMO_2X1):
        return None

    if valor_promocion_raw is None or valor_promocion_raw == '':
        raise ValueError(f"La promoción '{tipo}' requiere un valor de promoción.")

    if isinstance(valor_promocion_raw, float):
        raise ValueError("El valor de promoción debe enviarse como decimal, no como float.")

    try:
        valor = Decimal(str(valor_promocion_raw).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("El valor de promoción debe ser un número decimal válido.")

    if not valor.is_finite():
        raise ValueError("El valor de promoción debe ser un número decimal finito.")

    if tipo == PROMO_DESCUENTO_PCT:
        if valor <= ZERO or valor > CIEN:
            raise ValueError(
                "El descuento porcentual debe ser mayor que 0 y menor o igual a 100."
            )
        return _cuantizar(valor)

    # PROMO_PRECIO_FIJO
    precio_dec = _a_decimal(precio, None)
    if precio_dec is None:
        raise ValueError("Debe indicar el precio del canal para aplicar un precio promocional.")
    if valor < ZERO:
        raise ValueError("El precio promocional no puede ser negativo.")
    if valor >= precio_dec:
        raise ValueError(
            "El precio promocional debe ser estrictamente menor que el precio del canal."
        )
    return _cuantizar(valor)
