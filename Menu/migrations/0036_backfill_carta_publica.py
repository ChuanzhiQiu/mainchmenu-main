"""
Data migration: backfill de la carta pública (secciones, visibilidad y fotos).

Objetivo
--------
Dejar el catálogo listo para la carta web / chatbot a partir de la carta
digitalizada curada (`CHATBOT_MAINCH_V1/app/data/menu.json`):

- `Categoria.grupo`: asigna la sección grande de la carta (Platillos,
  Colaciones y Extras u Otros).
- `Plato.descripcion`: reemplaza las descripciones pobres heredadas del POS por
  las descripciones curadas (ingredientes, variantes y acompañamientos).
- `Plato.visible_en_carta`: oculta insumos de POS, extras genéricos y platos de
  temporada que no deben publicarse.
- `Menu`: activa y ordena los combos/promos de la carta con su `detalle` curado.

Reglas
------
- Multi-tenant: se opera restaurante por restaurante (`apps.get_model`), sin IDs
  hardcodeados; los datos curados se aplican a cualquier tenant que tenga esos
  nombres.
- Idempotente: se puede re-ejecutar sin efectos acumulativos.
- No destruye historial: nunca se borran platos ni menús, y los platos genéricos
  archivados (`activo=False`) conservan ese estado.
- Auto-contenido: el diccionario curado vive dentro de esta migración para que el
  deploy en producción no dependa de archivos externos.
"""

from django.db import migrations

# ------------------------------------------------------------------------------
# Sección de carta por categoría.
# ------------------------------------------------------------------------------
GRUPO_POR_CATEGORIA = {
    'Arroces': 'Platillos',
    'Vegetariano': 'Platillos',
    'Pollo': 'Platillos',
    'Cerdo': 'Platillos',
    'Vacuno': 'Platillos',
    'Carnes Surtidas': 'Platillos',
    'Extras': 'Colaciones y Extras',
    'Colaciones': 'Colaciones y Extras',
    'Desayunos': 'Colaciones y Extras',
    'Bebidas': 'Otros',
}

# Categorías cuyos platos jamás se publican en la carta (bebidas = insumo POS).
CATEGORIAS_OCULTAS = {'Bebidas'}

# Platos de POS / insumos / temporada que no se publican en la carta.
PLATOS_OCULTOS = {
    'Salsa',
    'Vaso Plástico',
    'Menú Junaeb',
    'Extra',
    'Consomé de Pollo',
}

# ------------------------------------------------------------------------------
# Descripciones curadas (fuente: CHATBOT_MAINCH_V1/app/data/menu.json).
# ------------------------------------------------------------------------------
DESCRIPCIONES_PLATOS = {
    # --- Sección "Colaciones y Extras" ---
    'Wantán Frito (4 unidades)': '',
    'Wantán Frito (8 unidades)': '',
    'Arrollado Primavera (3 unidades)': '',
    'Arrollado Primavera (6 unidades)': 'Rellenos con carne y verduras',
    'Arrollado Jamón Queso (3 unidades)': '',
    'Arrollado Jamón Queso (6 unidades)': '',
    'Papa Sola': 'Papas fritas solas',
    'Colación Pollo con Diente de Dragón': (
        'Pollo salteado con brotes de dientes de dragón y cebollín, c/ arroz chaufán'
    ),
    'Colación Pollo Piña': (
        'Pollo rebosado y frito con trozos de piña y salsa tamarindo, c/ arroz chaufán'
    ),
    'Colación Carne Mongoliana': (
        'Carne salteada con cebollín y zanahoria (vacuno, pollo o mixto), '
        'sin ají (ají opcional solo a pedido), c/ arroz chaufán'
    ),
    'Colación Carne Mongoliana (solo cerdo)': (
        'Cerdo salteado con cebollín y zanahoria, sin ají '
        '(ají opcional solo a pedido), c/ arroz chaufán'
    ),
    'Colación Chapsui Especial': (
        'Carnes mixtas (vacuno, pollo y cerdo) con salteado de verduras '
        '(apio, zapallo italiano, zanahoria, coliflor y alga), c/ arroz chaufán'
    ),
    'Colación Chaumín Especial': (
        'Carnes mixtas (vacuno, pollo y cerdo) con salteado de verduras '
        '(apio, zapallo italiano, zanahoria, coliflor y alga) y fideos '
        'sazonados con soya (sin arroz)'
    ),
    'Colación Vegetariana': (
        'Salteado de verduras (apio, zapallo italiano, zanahoria, coliflor y alga). '
        'Puede ser 6.1 chapsui de verduras con arroz chaufán (opción vegana con '
        'arroz blanco) o 6.2 chaumín de verduras (fideos sazonados con soya)'
    ),
    'Colación Chaumín Mongoliano': (
        'Carne mongoliana a elección (vacuno, pollo o mixto) con zanahoria, '
        'cebollín y fideos sazonados con soya (sin arroz)'
    ),
    'Colación Chaumín Mongoliano (solo cerdo)': (
        'Cerdo mongoliano con zanahoria, cebollín y fideos sazonados con soya (sin arroz)'
    ),
    'Colación Pollo Keitén': (
        'Pollo rebosado y frito con salteado de verduras (apio, zapallo italiano, '
        'zanahoria, coliflor) y maní con un toque de salsa agridulce, c/ arroz chaufán'
    ),
    'Colación Cerdo Tausi': (
        'Cerdo salteado con salsa de porotos negros chinos, un toque amargo y '
        'ahumado, c/ arroz chaufán'
    ),
    'Colación Carne Mongoliana + Papas Fritas': (
        'Carne mongoliana a elección (vacuno, pollo o mixto) con zanahoria, '
        'cebollín y sazonados con soya, más porción de papas fritas'
    ),
    'Colación Cerdo Mongoliano + Papas Fritas': (
        'Cerdo mongoliano con zanahoria, cebollín y sazonado con soya, '
        'más porción de papas fritas'
    ),
    'Bao zi (pollo, cerdo o vegetariano)': '',
    # --- Sección "Platillos" ---
    'Arroz Blanco': '',
    'Arroz Chaufán': '',
    'Arroz Especial': '',
    'Chaumín Especial': (
        'Fideos salteados con carnes surtidas (vacuno, pollo y cerdo), sin arroz'
    ),
    'Chapsui de Verduras': 'Verduras surtidas salteadas',
    'Chaumín de Verduras': 'Fideos salteados con verduras (sin arroz)',
    'Chapsui de Pollo': 'Pollo salteado con verduras',
    'Pollo Tausi': 'Pollo salteado con salsa de porotos negros',
    'Pollo Piña': 'Pollo arrebosado con piña y salsa tamarindo',
    'Pollo Keitén': 'Pollo con verduras y maní',
    'Cerdo al Ajo': 'Cerdo salteado con salsa de ajo',
    'Cerdo Tausi': 'Cerdo salteado con salsa de porotos negros',
    'Carne Mongoliana': (
        'Carne salteada con cebollín y zanahoria, sin ají '
        '(ají opcional solo si el cliente lo pide)'
    ),
    'Carne Tausi': 'Carne salteada con salsa de porotos negros',
    'Chapsui de Carne': 'Carne salteada con verduras',
    'Chapsui Especial': 'Carnes surtidas (vacuno, pollo y cerdo) salteadas',
    'Fuyón Especial': 'Tortilla de huevo con carnes surtidas (vacuno, pollo y cerdo)',
    'Especial Mainch': (
        'Carnes surtidas (vacuno, pollo y cerdo), camarón y fideos de arroz'
    ),
}

# Variantes numeradas creadas por `0031_colaciones_variantes_numeradas`.
# Las descripciones viejas eran meros placeholders ("Vacuno salteado c/ arroz
# chaufán"); aquí se enriquecen manteniendo `sin ají`, `sin arroz` y el mixto.
DESCRIPCIONES_VARIANTES = {
    # 3.x — Colaciones Carne Mongoliana
    'Colación Carne Mongoliana (Vacuno)': (
        'Vacuno salteado con cebollín y zanahoria, sin ají (ají opcional solo a '
        'pedido), c/ arroz chaufán'
    ),
    'Colación Carne Mongoliana (Pollo)': (
        'Pollo salteado con cebollín y zanahoria, sin ají (ají opcional solo a '
        'pedido), c/ arroz chaufán'
    ),
    'Colación Carne Mongoliana (Mixto)': (
        'Vacuno y pollo salteados con cebollín y zanahoria, sin ají (ají opcional '
        'solo a pedido), c/ arroz chaufán'
    ),
    # 7.x — Colaciones Chaumín Mongoliano
    'Colación Chaumín Mongoliano (Vacuno)': (
        'Vacuno mongoliano con zanahoria, cebollín y fideos sazonados con soya (sin arroz)'
    ),
    'Colación Chaumín Mongoliano (Pollo)': (
        'Pollo mongoliano con zanahoria, cebollín y fideos sazonados con soya (sin arroz)'
    ),
    'Colación Chaumín Mongoliano (Mixto)': (
        'Vacuno y pollo mongolianitos con zanahoria, cebollín y fideos sazonados '
        'con soya (sin arroz)'
    ),
    # 10.x — Colaciones Carne Mongoliana + Papas Fritas
    'Colación Carne Mongoliana + Papas Fritas (Vacuno)': (
        'Vacuno mongoliano con zanahoria, cebollín y sazonado con soya, más '
        'porción de papas fritas'
    ),
    'Colación Carne Mongoliana + Papas Fritas (Pollo)': (
        'Pollo mongoliano con zanahoria, cebollín y sazonado con soya, más '
        'porción de papas fritas'
    ),
    'Colación Carne Mongoliana + Papas Fritas (Mixto)': (
        'Vacuno y pollo mongolianos con zanahoria, cebollín y sazonado con soya, '
        'más porción de papas fritas'
    ),
}

# ------------------------------------------------------------------------------
# Combos / promociones de la carta.
# ------------------------------------------------------------------------------
MENUS_CARTA = {
    'Menú para 2 personas': {
        'activo': True,
        'visible_en_carta': True,
        'grupo': 'Platillos',
        'orden': 1,
        'descripcion': (
            '1 wantán frito, 1 chapsui especial, 1 carne mongoliana, 2 arroz chaufán'
        ),
    },
    'Menú para 3 personas': {
        'activo': True,
        'visible_en_carta': True,
        'grupo': 'Platillos',
        'orden': 2,
        'descripcion': (
            '1 wantán frito, 1 arrollado primavera, 1 chapsui especial, 1 carne '
            'mongoliana, 1 pollo piña, 3 arroz chaufán'
        ),
    },
    'Menú para 4 personas': {
        'activo': True,
        'visible_en_carta': True,
        'grupo': 'Platillos',
        'orden': 3,
        'descripcion': (
            '1 wantán frito, 1 arrollado primavera, 1 pollo keitén, 1 carne '
            'mongoliana, 1 cerdo tausi, 1 fuyón especial, 4 arroz chaufán'
        ),
    },
    'Menú para 6 personas': {
        'activo': True,
        'visible_en_carta': True,
        'grupo': 'Platillos',
        'orden': 4,
        'descripcion': (
            '2 wantán frito, 2 arrollado primavera, 1 chapsui de verduras, 1 carne '
            'mongoliana, 1 pollo piña, 1 cerdo al ajo, 1 chaumín especial, '
            '1 fuyón especial, 6 arroz chaufán'
        ),
    },
    'Promo 2 Bao zi': {
        'activo': True,
        'visible_en_carta': True,
        'grupo': 'Colaciones y Extras',
        'orden': 1,
        'descripcion': (
            '2 bao zi a elección (pollo, cerdo o vegetariano; rellenos iguales o distintos)'
        ),
    },
    'Promo Consomé + Bao zi': {
        'activo': True,
        'visible_en_carta': False,
        'grupo': 'Colaciones y Extras',
        'orden': 2,
        'descripcion': '1 consomé de pollo + 1 bao zi (pollo, cerdo o vegetariano)',
    },
    'Promo Consomé + 2 Bao zi': {
        'activo': True,
        'visible_en_carta': False,
        'grupo': 'Colaciones y Extras',
        'orden': 3,
        'descripcion': (
            '1 consomé de pollo + 2 bao zi a elección (pollo, cerdo o vegetariano)'
        ),
    },
}


def _restaurante_ids(Plato, Categoria, Menu):
    """Universo de tenants presentes en el catálogo (sin IDs hardcodeados)."""
    ids = set()
    for Modelo in (Plato, Categoria, Menu):
        ids.update(
            Modelo.objects.order_by()
            .exclude(restaurante_id__isnull=True)
            .values_list('restaurante_id', flat=True)
            .distinct()
        )
    return sorted(ids)


def forward(apps, schema_editor):
    Categoria = apps.get_model('Menu', 'Categoria')
    Plato = apps.get_model('Menu', 'Plato')
    Menu = apps.get_model('Menu', 'Menu')

    for restaurante_id in _restaurante_ids(Plato, Categoria, Menu):
        # 1. Sección de carta por categoría.
        for nombre, grupo in GRUPO_POR_CATEGORIA.items():
            Categoria.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre
            ).update(grupo=grupo)

        # 2. Visibilidad de platos: bebidas (insumo POS) + extras/temporada.
        Plato.objects.filter(
            restaurante_id=restaurante_id,
            categoria__nombre__in=CATEGORIAS_OCULTAS,
        ).update(visible_en_carta=False)

        Plato.objects.filter(
            restaurante_id=restaurante_id, nombre__in=PLATOS_OCULTOS
        ).update(visible_en_carta=False)

        # 3. Descripciones curadas. Se escribe siempre (idempotente) y nunca se
        #    toca `activo`: los genéricos archivados por 0031 siguen archivados.
        for nombre, descripcion in DESCRIPCIONES_PLATOS.items():
            Plato.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre
            ).update(descripcion=descripcion)

        for nombre, descripcion in DESCRIPCIONES_VARIANTES.items():
            Plato.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre
            ).update(descripcion=descripcion)

        # 4. Combos y promociones de la carta.
        for nombre, defaults in MENUS_CARTA.items():
            Menu.objects.filter(
                restaurante_id=restaurante_id, nombre=nombre
            ).update(**defaults)


class Migration(migrations.Migration):

    dependencies = [
        ('Menu', '0035_carta_publica_y_fotos'),
    ]

    operations = [
        migrations.RunPython(forward, migrations.RunPython.noop),
    ]
