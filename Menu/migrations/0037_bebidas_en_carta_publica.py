"""
Data migration: publica "Bebidas" en la carta web / chatbot y limpia el
placeholder de descripción heredado del POS.

Contexto
--------
`0036_backfill_carta_publica` dejó las categorías "Bebidas" en `grupo="Otros"`
(tratadas como insumo interno de POS) y ocultó todos sus platos. El restaurante
sí vende bebidas en la carta, por lo que quedaban invisibles incluso al activar
"Visible en web y WhatsApp" en `Carta y Fotos`.

Además, la migración legacy (`Menu/management/commands/migrar_ventas.py`)
escribió `descripcion="Migrado desde base legacy."` como boilerplate interno en
los platos creados; ese texto nunca debe llegar al cliente.

Reglas
------
- Multi-tenant: se opera restaurante por restaurante con `apps.get_model`, sin
  IDs hardcodeados; el filtro por `restaurante_id` es explícito (AGENTS.md §2).
- Idempotente: re-ejecutar no acumula efectos.
- No destructivo con datos del dueño: solo se limpia la descripción cuando es
  EXACTAMENTE el placeholder (`descripcion.strip() == PLACEHOLDER`); cualquier
  descripción real escrita por el restaurante se preserva intacta.
"""

from django.db import migrations

# Categoría que pasa a publicarse como "Colaciones y Extras".
CATEGORIA_BEBIDAS = 'Bebidas'
GRUPO_BEBIDAS = 'Colaciones y Extras'

# Boilerplate interno de la migración legacy; jamás se publica al cliente.
PLACEHOLDER_LEGACY = 'Migrado desde base legacy.'


def _restaurante_ids(Plato, Categoria):
    """Universo de tenants presentes en el catálogo (sin IDs hardcodeados)."""
    ids = set()
    for Modelo in (Plato, Categoria):
        ids.update(
            Modelo.objects.order_by()
            .exclude(restaurante_id__isnull=True)
            .values_list('restaurante_id', flat=True)
            .distinct()
        )
    return sorted(ids)


def _limpia_placeholder(Plato, queryset):
    """
    Vacía `descripcion` solo donde vale exactamente el placeholder legacy.

    Se resuelve por IDs para no depender de `iexact/trim` en SQL: PostgreSQL y
    SQLite difieren en el plegado de mayúsculas, y aquí solo interesa el texto
    literal escrito por `migrar_ventas`.
    """
    ids = [
        plato_id
        for plato_id, descripcion in queryset.values_list('id', 'descripcion')
        if (descripcion or '').strip() == PLACEHOLDER_LEGACY
    ]
    if ids:
        Plato.objects.filter(id__in=ids).update(descripcion='')


def forward(apps, schema_editor):
    Categoria = apps.get_model('Menu', 'Categoria')
    Plato = apps.get_model('Menu', 'Plato')

    for restaurante_id in _restaurante_ids(Plato, Categoria):
        # 1. "Bebidas" pasa a la sección pública "Colaciones y Extras".
        categorias_bebidas = Categoria.objects.filter(
            restaurante_id=restaurante_id, nombre__iexact=CATEGORIA_BEBIDAS
        )
        categorias_bebidas.update(grupo=GRUPO_BEBIDAS)

        # 2. Sus platos activos se publican (el dueño puede desmarcarlos luego).
        Plato.objects.filter(
            restaurante_id=restaurante_id,
            activo=True,
            categoria__nombre__iexact=CATEGORIA_BEBIDAS,
        ).update(visible_en_carta=True)

        # 3. Se limpia el placeholder legacy en TODO el catálogo del tenant.
        _limpia_placeholder(
            Plato, Plato.objects.filter(restaurante_id=restaurante_id)
        )


class Migration(migrations.Migration):

    dependencies = [
        ('Menu', '0036_backfill_carta_publica'),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
