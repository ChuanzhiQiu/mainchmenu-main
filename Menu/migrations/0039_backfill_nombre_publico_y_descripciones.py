"""
Data migration: nombre público de la carta + correcciones de descripciones.

Contexto
--------
`Plato.nombre` es la etiqueta cruda del botón del POS, que además viaja a la
comanda térmica de cocina y forma parte de `unique_together` con el
restaurante. Ese texto ("Bao p c v", "Arrollado jamon 3u") no es apto para el
cliente final, así que la carta web / chatbot publica `Plato.nombre_publico`
(campo agregado en `0038_plato_nombre_publico`).

Esta migración backfillea `nombre_publico` para los platos que hoy tienen la
etiqueta del POS como nombre, y corrige descripciones puntuales que llegaban
al cliente incompletas (mongoliana sin "mongoliano", chaumín sin "sin arroz").

Reglas
------
- NUNCA se modifica `Plato.nombre`: es la etiqueta del POS, de la comanda de
  cocina y una restricción `unique_together` (AGENTS.md §2 y §3).
- Multi-tenant: se opera restaurante por restaurante con `apps.get_model`, sin
  IDs hardcodeados; el filtro por `restaurante_id` es explícito.
- Idempotente: `nombre_publico` solo se escribe cuando está vacío, por lo que
  un nombre personalizado por el dueño jamás se pisa; las descripciones solo se
  tocan con la composición quirúrgica descrita abajo.
- Auto-contenido: el diccionario curado vive dentro de la migración para que el
  deploy en producción no dependa de archivos externos.
"""

from django.db import migrations

# ------------------------------------------------------------------------------
# Nombre público por `numero_carta` (colaciones numeradas de `0031`).
# ------------------------------------------------------------------------------
NOMBRES_PUBLICOS_POR_NUMERO = {
    '1': 'Colación Pollo con Diente de Dragón',
    '2': 'Colación Pollo Piña',
    '3.1': 'Colación Carne Mongoliana (Vacuno)',
    '3.2': 'Colación Carne Mongoliana (Pollo)',
    '3.3': 'Colación Carne Mongoliana (solo cerdo)',
    '3.4': 'Colación Carne Mongoliana (Mixto)',
    '4': 'Colación Chapsui Especial',
    '5': 'Colación Chaumín Especial',
    '6.1': 'Colación Chaumín Vegetariano',
    '6.2': 'Colación Vegetariana',
    '7.1': 'Colación Chaumín Mongoliano (Vacuno)',
    '7.2': 'Colación Chaumín Mongoliano (Pollo)',
    '7.3': 'Colación Chaumín Mongoliano (solo cerdo)',
    '7.4': 'Colación Chaumín Mongoliano (Mixto)',
    '8': 'Colación Pollo Keitén',
    '9': 'Colación Cerdo Tausi',
    '10.1': 'Colación Carne Mongoliana + Papas Fritas (Vacuno)',
    '10.2': 'Colación Carne Mongoliana + Papas Fritas (Pollo)',
    '10.3': 'Colación Carne Mongoliana + Papas Fritas (Mixto)',
    '10.4': 'Colación Cerdo Mongoliano + Papas Fritas',
}

# ------------------------------------------------------------------------------
# Nombre público por `nombre` crudo del POS (desayunos y extras sin número).
# La clave va en minúsculas y sin espacios sobrantes.
# ------------------------------------------------------------------------------
NOMBRES_PUBLICOS_POR_NOMBRE = {
    'bao p c v': 'Bao zi (pollo, cerdo o vegetariano)',
    'bao 2x p c v': 'Promo 2 Bao zi',
    'arrollado jamon 3u': 'Arrollado Jamón Queso (3 unidades)',
    'arrollado jamón 3u': 'Arrollado Jamón Queso (3 unidades)',
    'arrollado jamon 3 unidades': 'Arrollado Jamón Queso (3 unidades)',
    'arrollado jamón 3 unidades': 'Arrollado Jamón Queso (3 unidades)',
    'arrollado jamon 6u': 'Arrollado Jamón Queso (6 unidades)',
    'arrollado jamón 6u': 'Arrollado Jamón Queso (6 unidades)',
    'arrollado primavera 3u': 'Arrollado Primavera (3 unidades)',
    'arrollado primavera 6u': 'Arrollado Primavera (6 unidades)',
    'wantan frito 4u': 'Wantán Frito (4 unidades)',
    'wantán frito 4u': 'Wantán Frito (4 unidades)',
    'wantan frito 8u': 'Wantán Frito (8 unidades)',
    'wantán frito 8u': 'Wantán Frito (8 unidades)',
    'extra papas frita': 'Extra Papas Fritas',
}

# ------------------------------------------------------------------------------
# Descripciones: variantes mongolianas que no decían "mongoliano".
# ------------------------------------------------------------------------------
DESCRIPCIONES_MONGOLIANAS = {
    '3.1': (
        'Vacuno mongoliano salteado con cebollín y zanahoria, sin ají '
        '(ají opcional solo a pedido), c/ arroz chaufán'
    ),
    '3.2': (
        'Pollo mongoliano salteado con cebollín y zanahoria, sin ají '
        '(ají opcional solo a pedido), c/ arroz chaufán'
    ),
    '3.3': (
        'Cerdo mongoliano salteado con cebollín y zanahoria, sin ají '
        '(ají opcional solo a pedido), c/ arroz chaufán'
    ),
    '3.4': (
        'Vacuno, cerdo y pollo mongoliano salteado con cebollín y zanahoria, '
        'sin ají (ají opcional solo a pedido), c/ arroz chaufán'
    ),
}

# Descripción curada del Chaumín Especial (sin arroz, carnes surtidas).
DESCRIPCION_CHAUMIN_ESPECIAL = (
    'Fideos salteados con carnes surtidas (vacuno, pollo y cerdo), sin arroz'
)
NOMBRES_CHAUMIN_ESPECIAL = {'chaumín especial', 'chaumin especial'}

# Descripciones de los Bao zi (solo si el tenant no escribió ninguna).
DESCRIPCION_BAO = (
    'Pan chino al vapor con relleno a elección: pollo, cerdo o vegetariano'
)
DESCRIPCION_PROMO_BAO = (
    'Promoción de 2 Bao zi con rellenos a elección: pollo, cerdo o vegetariano '
    '(iguales o distintos)'
)


def _restaurante_ids(Plato):
    """Universo de tenants presentes en el catálogo (sin IDs hardcodeados)."""
    return sorted(
        set(
            Plato.objects.order_by()
            .exclude(restaurante_id__isnull=True)
            .values_list('restaurante_id', flat=True)
            .distinct()
        )
    )


def _clave_nombre(nombre):
    """Normaliza el nombre crudo del POS para buscarlo en el diccionario."""
    return (nombre or '').strip().lower()


def _sin_puntuacion_final(texto):
    """Quita comas/puntos sueltos al final de una frase antes de agregar sufijo."""
    return (texto or '').strip().rstrip(',;.').strip()


def _backfill_nombres_publicos(Plato, restaurante_id):
    """Escribe `nombre_publico` SOLO donde está vacío (nunca pisa al dueño)."""
    # 1. Platos numerados por `numero_carta` (colaciones 1..10.4).
    for numero, nombre_publico in NOMBRES_PUBLICOS_POR_NUMERO.items():
        for plato in Plato.objects.filter(
            restaurante_id=restaurante_id, numero_carta=numero
        ).only('id', 'nombre_publico'):
            if (plato.nombre_publico or '').strip():
                continue
            Plato.objects.filter(id=plato.id).update(nombre_publico=nombre_publico)

    # 2. Desayunos y extras sin número: se resuelven por el nombre crudo del POS.
    #    Se recorre en Python porque el nombre puede venir con tildes o mayúsculas
    #    distintas y el plegado de mayúsculas difiere entre PostgreSQL y SQLite.
    for plato in Plato.objects.filter(restaurante_id=restaurante_id).only(
        'id', 'nombre', 'nombre_publico'
    ):
        nombre_publico = NOMBRES_PUBLICOS_POR_NOMBRE.get(_clave_nombre(plato.nombre))
        if not nombre_publico:
            continue
        if (plato.nombre_publico or '').strip():
            continue
        Plato.objects.filter(id=plato.id).update(nombre_publico=nombre_publico)


def _enriquecer_descripciones(Plato, restaurante_id):
    """Corrige descripciones puntuales sin pisar textos ya correctos."""
    for numero, descripcion in DESCRIPCIONES_MONGOLIANAS.items():
        for plato in Plato.objects.filter(
            restaurante_id=restaurante_id, numero_carta=numero
        ).only('id', 'descripcion'):
            actual = (plato.descripcion or '')
            if 'mongolian' in actual.lower():
                continue
            Plato.objects.filter(id=plato.id).update(descripcion=descripcion)

    # Chaumín Especial se resuelve antes que la regla genérica del N° 5: su
    # descripción curada ya incluye "sin arroz" y el sufijo genérico quedaría
    # redundante ("... (sin arroz)").
    for plato in Plato.objects.filter(restaurante_id=restaurante_id).only(
        'id', 'nombre', 'descripcion'
    ):
        clave_nombre = _clave_nombre(plato.nombre)
        actual = (plato.descripcion or '').strip()

        if clave_nombre in NOMBRES_CHAUMIN_ESPECIAL:
            if actual.endswith(',') or 'sin arroz' not in actual.lower():
                Plato.objects.filter(id=plato.id).update(
                    descripcion=DESCRIPCION_CHAUMIN_ESPECIAL
                )
            continue

        if clave_nombre in ('bao p c v', 'bao 2x p c v') and not actual:
            Plato.objects.filter(id=plato.id).update(
                descripcion=(
                    DESCRIPCION_PROMO_BAO
                    if clave_nombre == 'bao 2x p c v'
                    else DESCRIPCION_BAO
                )
            )

    for plato in Plato.objects.filter(
        restaurante_id=restaurante_id, numero_carta='5'
    ).only('id', 'descripcion'):
        actual = (plato.descripcion or '').strip()
        if not actual or 'sin arroz' in actual.lower():
            continue
        Plato.objects.filter(id=plato.id).update(
            descripcion=_sin_puntuacion_final(actual) + ' (sin arroz)'
        )


def forward(apps, schema_editor):
    Plato = apps.get_model('Menu', 'Plato')

    for restaurante_id in _restaurante_ids(Plato):
        _backfill_nombres_publicos(Plato, restaurante_id)
        _enriquecer_descripciones(Plato, restaurante_id)


class Migration(migrations.Migration):

    dependencies = [
        ('Menu', '0038_plato_nombre_publico'),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
