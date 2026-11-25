"""
Data migration: numera la carta de colaciones y desagrega las colaciones
genéricas multi-proteína en variantes numeradas (Vacuno / Pollo / Mixto).

Reglas:
- Multi-tenant: se opera restaurante por restaurante, nunca con IDs hardcodeados.
- Idempotente: `get_or_create` por (restaurante, nombre); sólo se completan
  campos vacíos y nunca se elimina historial de ventas.
- Los platos genéricos se archivan (`activo=False`) en lugar de borrarse, por lo
  que las `OrdenItem` históricas conservan su FK intacta.
"""

from django.db import migrations

# Colaciones con código de carta fijo (match exacto por nombre).
NUMEROS_CARTA = {
    'Colación Pollo con Diente de Dragón': '1',
    'Colación Pollo Piña': '2',
    'Colación Carne Mongoliana (solo cerdo)': '3.4',
    'Colación Chapsui Especial': '4',
    'Colación Chaumín Especial': '5',
    'Colación Vegetariana': '6',
    'Colación Chaumín Mongoliano (solo cerdo)': '7.4',
    'Colación Pollo Keitén': '8',
    'Colación Cerdo Tausi': '9',
    'Colación Cerdo Mongoliano + Papas Fritas': '10.4',
}

# Genéricos multi-proteína -> variantes numeradas.
VARIANTES = {
    'Colación Carne Mongoliana': [
        ('Colación Carne Mongoliana (Vacuno)', '3.1', 'Vacuno salteado c/ arroz chaufán'),
        ('Colación Carne Mongoliana (Pollo)', '3.2', 'Pollo salteado c/ arroz chaufán'),
        ('Colación Carne Mongoliana (Mixto)', '3.3', 'Vacuno y pollo c/ arroz chaufán'),
    ],
    'Colación Chaumín Mongoliano': [
        ('Colación Chaumín Mongoliano (Vacuno)', '7.1', 'Chaumín salteado con vacuno'),
        ('Colación Chaumín Mongoliano (Pollo)', '7.2', 'Chaumín salteado con pollo'),
        ('Colación Chaumín Mongoliano (Mixto)', '7.3', 'Chaumín mixto (vacuno y pollo)'),
    ],
    'Colación Carne Mongoliana + Papas Fritas': [
        ('Colación Carne Mongoliana + Papas Fritas (Vacuno)', '10.1', 'Vacuno salteado + papas fritas'),
        ('Colación Carne Mongoliana + Papas Fritas (Pollo)', '10.2', 'Pollo salteado + papas fritas'),
        ('Colación Carne Mongoliana + Papas Fritas (Mixto)', '10.3', 'Mixto (vacuno y pollo) + papas fritas'),
    ],
}

# Nombres creados por esta migración (usados por el reverse para restaurar el genérico).
VARIANT_NAMES = {nombre for variantes in VARIANTES.values() for nombre, _, _ in variantes}


def _restaurante_ids(Plato):
    return list(
        Plato.objects.order_by()
        .values_list('restaurante_id', flat=True)
        .distinct()
    )


def forward(apps, schema_editor):
    Plato = apps.get_model('Menu', 'Plato')

    for restaurante_id in _restaurante_ids(Plato):
        # 1. Numerar colaciones de match exacto (sólo si aún no tienen número).
        for nombre, numero in NUMEROS_CARTA.items():
            Plato.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre, numero_carta=''
            ).update(numero_carta=numero)

        # Compatibilidad con filas con numero_carta NULL (por si existiera dato previo).
        Plato.objects.filter(
            restaurante_id=restaurante_id, numero_carta__isnull=True
        ).update(numero_carta='')

        # 2. Desagregar genéricos multi-proteína.
        for generico_nombre, variantes in VARIANTES.items():
            genericos = list(
                Plato.objects.filter(
                    restaurante_id=restaurante_id,
                    nombre=generico_nombre,
                    activo=True,
                )
            )
            if not genericos:
                # Si ya fue procesado en una corrida anterior, aseguramos que las
                # variantes existentes queden numeradas y activas.
                genericos = list(
                    Plato.objects.filter(
                        restaurante_id=restaurante_id, nombre=generico_nombre
                    )
                )

            for generico in genericos:
                for variante_nombre, numero, descripcion in variantes:
                    variante, created = Plato.objects.get_or_create(
                        restaurante_id=restaurante_id,
                        nombre=variante_nombre,
                        defaults={
                            'valor': generico.valor,
                            'categoria_id': generico.categoria_id,
                            'descripcion': descripcion,
                            'numero_carta': numero,
                            'activo': True,
                        },
                    )
                    if created:
                        continue
                    campos = []
                    if (variante.numero_carta or '').strip() == '':
                        variante.numero_carta = numero
                        campos.append('numero_carta')
                    if not variante.activo:
                        variante.activo = True
                        campos.append('activo')
                    if not (variante.descripcion or '').strip():
                        variante.descripcion = descripcion
                        campos.append('descripcion')
                    if campos:
                        variante.save(update_fields=campos)

                # Archivar el genérico (conserva historial de OrdenItem).
                if generico.activo:
                    Plato.objects.filter(pk=generico.pk).update(activo=False)


def reverse(apps, schema_editor):
    """Reactiva los genéricos archivados y limpia los códigos de carta agregados.

    No elimina platos ni órdenes: las variantes creadas se archivan para no
    romper el historial de ventas.
    """
    Plato = apps.get_model('Menu', 'Plato')

    for restaurante_id in _restaurante_ids(Plato):
        for generico_nombre in VARIANTES:
            Plato.objects.filter(
                restaurante_id=restaurante_id, nombre=generico_nombre
            ).update(activo=True)

        Plato.objects.filter(
            restaurante_id=restaurante_id, nombre__in=VARIANT_NAMES
        ).update(activo=False)

        for nombre, numero in NUMEROS_CARTA.items():
            Plato.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre, numero_carta=numero
            ).update(numero_carta='')


class Migration(migrations.Migration):

    dependencies = [
        ('Menu', '0030_plato_activo_plato_numero_carta_and_more'),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
