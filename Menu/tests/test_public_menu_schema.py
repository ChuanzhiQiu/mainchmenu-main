"""
Tests de la Fase 1.1 — Carta Pública y Fotos.

Cubren:
1. Defaults y campos nuevos en `Categoria`, `Plato` y `Menu`.
2. El backfill de datos `0036_backfill_carta_publica` sobre datos realistas de
   un tenant (grupos, visibilidad, descripciones curadas y combos).
3. La migración `0037_bebidas_en_carta_publica`: bebidas publicadas, sección
   "Colaciones y Extras" y limpieza del placeholder legacy.
4. Idempotencia de ambos backfills al re-ejecutarse.
"""

from importlib import import_module

from django.test import TestCase

from Menu.models import Categoria, Menu, Plato, Restaurante

backfill = import_module('Menu.migrations.0036_backfill_carta_publica')
FORWARD = backfill.forward
bebidas_migration = import_module('Menu.migrations.0037_bebidas_en_carta_publica')
FORWARD_BEBIDAS = bebidas_migration.forward
PLACEHOLDER_LEGACY = 'Migrado desde base legacy.'


class PublicMenuSchemaTests(TestCase):
    """Estructura del esquema: campos, defaults y choices."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Test", slug="mainch-test")

    def test_categoria_grupo_default(self):
        categoria = Categoria.objects.create(restaurante=self.tenant, nombre="Arroces")
        self.assertEqual(categoria.grupo, "Platillos")
        self.assertIn(
            ("Colaciones y Extras", "Colaciones y Extras"),
            Categoria._meta.get_field('grupo').choices,
        )

    def test_plato_campos_carta_publica(self):
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Carne Mongoliana", valor=6800
        )
        self.assertTrue(plato.visible_en_carta)
        self.assertEqual(plato.imagen_url, "")

        campo = Plato._meta.get_field('visible_en_carta')
        self.assertTrue(campo.db_index)
        self.assertEqual(Plato._meta.get_field('imagen_url').max_length, 500)

    def test_menu_campos_carta_publica(self):
        categoria = Categoria.objects.create(restaurante=self.tenant, nombre="Colaciones")
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Bao zi", valor=1500, categoria=categoria
        )
        combo = Menu.objects.create(
            restaurante=self.tenant, nombre="Promo 2 Bao zi", precio_menus=2500
        )
        combo.platos.add(plato)

        self.assertTrue(combo.activo)
        self.assertTrue(combo.visible_en_carta)
        self.assertEqual(combo.grupo, "Platillos")
        self.assertEqual(combo.orden, 0)
        self.assertEqual(combo.imagen_url, "")

        for campo in ('activo', 'visible_en_carta'):
            self.assertTrue(Menu._meta.get_field(campo).db_index)


class BackfillCartaPublicaTests(TestCase):
    """Backfill `0036`: secciones, visibilidad y descripciones curadas."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Backfill", slug="mainch-backfill")
        cls.otro_tenant = Restaurante.objects.create(
            nombre="Otro Tenant", slug="otro-tenant-backfill"
        )

    def _crear_catalogo(self, restaurante):
        """Catálogo mínimo representativo de la carta real del restaurante."""
        categorias = {}
        for nombre in (
            'Arroces', 'Pollo', 'Vacuno', 'Bebidas', 'Extras', 'Colaciones', 'Desayunos',
        ):
            categorias[nombre] = Categoria.objects.create(
                restaurante=restaurante, nombre=nombre
            )

        datos_platos = [
            # (nombre, categoria, activo, descripcion previa)
            ('Arroz Chaufán', 'Arroces', True, ''),
            ('Carne Mongoliana', 'Vacuno', True, 'Carne salteada'),
            ('Colación Carne Mongoliana', 'Colaciones', False, 'Carne salteada c/ arroz'),
            ('Colación Chaumín Mongoliano', 'Colaciones', False, 'Chaumín salteado'),
            ('Colación Carne Mongoliana + Papas Fritas', 'Colaciones', False, 'x'),
            ('Colación Carne Mongoliana (Vacuno)', 'Colaciones', True, 'Vacuno salteado c/ arroz chaufán'),
            ('Colación Carne Mongoliana (Pollo)', 'Colaciones', True, 'Pollo salteado c/ arroz chaufán'),
            ('Colación Carne Mongoliana (Mixto)', 'Colaciones', True, 'Vacuno y pollo c/ arroz chaufán'),
            ('Colación Chaumín Mongoliano (Vacuno)', 'Colaciones', True, 'Chaumín salteado con vacuno'),
            ('Colación Chaumín Mongoliano (Pollo)', 'Colaciones', True, 'Chaumín salteado con pollo'),
            ('Colación Chaumín Mongoliano (Mixto)', 'Colaciones', True, 'Chaumín mixto (vacuno y pollo)'),
            ('Colación Carne Mongoliana + Papas Fritas (Vacuno)', 'Colaciones', True, 'Vacuno salteado + papas fritas'),
            ('Colación Carne Mongoliana + Papas Fritas (Pollo)', 'Colaciones', True, 'Pollo salteado + papas fritas'),
            ('Colación Carne Mongoliana + Papas Fritas (Mixto)', 'Colaciones', True, 'Mixto (vacuno y pollo) + papas fritas'),
            ('Colación Chaumín Especial', 'Colaciones', True, ''),
            ('Bao zi (pollo, cerdo o vegetariano)', 'Desayunos', True, ''),
            # Insumos / extras de POS que NO deben publicarse.
            ('Bebida Lata', 'Bebidas', True, ''),
            ('Jugo Natural', 'Bebidas', True, PLACEHOLDER_LEGACY),
            ('Salsa', 'Extras', True, ''),
            ('Vaso Plástico', 'Extras', True, ''),
            ('Menú Junaeb', 'Extras', True, ''),
            ('Extra', 'Extras', True, ''),
            ('Consomé de Pollo', 'Extras', True, ''),
        ]
        for nombre, cat, activo, descripcion in datos_platos:
            Plato.objects.create(
                restaurante=restaurante,
                nombre=nombre,
                valor=1000,
                categoria=categorias[cat],
                activo=activo,
                descripcion=descripcion,
            )

        combos = [
            ('Menú para 2 personas', 14900, ''),
            ('Menú para 3 personas', 25900, ''),
            ('Menú para 4 personas', 32900, ''),
            ('Menú para 6 personas', 47900, ''),
            ('Promo 2 Bao zi', 2500, ''),
            ('Promo Consomé + Bao zi', 3400, ''),
            ('Promo Consomé + 2 Bao zi', 4900, ''),
        ]
        for nombre, precio, descripcion in combos:
            Menu.objects.create(
                restaurante=restaurante,
                nombre=nombre,
                precio_menus=precio,
                descripcion=descripcion,
            )

    def setUp(self):
        self._crear_catalogo(self.tenant)
        self._crear_catalogo(self.otro_tenant)

    def _run_forward(self):
        FORWARD(import_module('django.apps').apps, None)

    def test_backfill_asigna_grupo_por_categoria(self):
        self._run_forward()
        for restaurante in (self.tenant, self.otro_tenant):
            for nombre in ('Arroces', 'Pollo', 'Vacuno'):
                self.assertEqual(
                    Categoria.objects.get(restaurante=restaurante, nombre=nombre).grupo,
                    "Platillos",
                )
            for nombre in ('Extras', 'Colaciones', 'Desayunos'):
                self.assertEqual(
                    Categoria.objects.get(restaurante=restaurante, nombre=nombre).grupo,
                    "Colaciones y Extras",
                )
            self.assertEqual(
                Categoria.objects.get(restaurante=restaurante, nombre='Bebidas').grupo,
                "Otros",
                msg="0036 deja Bebidas en 'Otros'; 0037 lo corrige.",
            )

    def test_backfill_0036_oculta_bebidas_extras_pos_y_consome(self):
        self._run_forward()
        ocultos = ('Bebida Lata', 'Salsa', 'Vaso Plástico', 'Menú Junaeb', 'Extra', 'Consomé de Pollo')
        for restaurante in (self.tenant, self.otro_tenant):
            for nombre in ocultos:
                self.assertFalse(
                    Plato.objects.get(restaurante=restaurante, nombre=nombre).visible_en_carta,
                    msg=f"'{nombre}' no debería publicarse en la carta.",
                )
            # Un plato de carta normal sigue visible.
            self.assertTrue(
                Plato.objects.get(restaurante=restaurante, nombre='Arroz Chaufán').visible_en_carta
            )

    def test_backfill_preserva_archivados_y_enriquece_genericos(self):
        self._run_forward()
        genericos = (
            'Colación Carne Mongoliana',
            'Colación Chaumín Mongoliano',
            'Colación Carne Mongoliana + Papas Fritas',
        )
        for nombre in genericos:
            plato = Plato.objects.get(restaurante=self.tenant, nombre=nombre)
            self.assertFalse(plato.activo, msg=f"'{nombre}' debe seguir archivado.")
            self.assertTrue(plato.descripcion, msg=f"'{nombre}' debe tener descripción curada.")

        self.assertIn(
            'sin ají',
            Plato.objects.get(
                restaurante=self.tenant, nombre='Colación Carne Mongoliana'
            ).descripcion,
        )
        self.assertIn(
            'sin arroz',
            Plato.objects.get(
                restaurante=self.tenant, nombre='Colación Chaumín Mongoliano'
            ).descripcion,
        )

    def test_backfill_enriquece_variantes_numeradas(self):
        self._run_forward()
        esperados = {
            'Colación Carne Mongoliana (Vacuno)': 'sin ají',
            'Colación Carne Mongoliana (Pollo)': 'sin ají',
            'Colación Carne Mongoliana (Mixto)': 'sin ají',
            'Colación Chaumín Mongoliano (Mixto)': 'sin arroz',
            'Colación Carne Mongoliana + Papas Fritas (Mixto)': 'papas fritas',
        }
        for nombre, fragmento in esperados.items():
            self.assertIn(
                fragmento,
                Plato.objects.get(restaurante=self.tenant, nombre=nombre).descripcion,
            )

        mixto = Plato.objects.get(
            restaurante=self.tenant, nombre='Colación Carne Mongoliana (Mixto)'
        )
        self.assertIn('vacuno y pollo', mixto.descripcion.lower())

    def test_backfill_descripcion_curada_especial(self):
        self._run_forward()
        chaumin = Plato.objects.get(
            restaurante=self.tenant, nombre='Colación Chaumín Especial'
        )
        self.assertIn('(vacuno, pollo y cerdo)', chaumin.descripcion)
        self.assertIn('(sin arroz)', chaumin.descripcion)

    def test_backfill_combos_y_promos(self):
        self._run_forward()
        for restaurante in (self.tenant, self.otro_tenant):
            for nombre, orden in (
                ('Menú para 2 personas', 1),
                ('Menú para 3 personas', 2),
                ('Menú para 4 personas', 3),
                ('Menú para 6 personas', 4),
            ):
                combo = Menu.objects.get(restaurante=restaurante, nombre=nombre)
                self.assertTrue(combo.activo)
                self.assertTrue(combo.visible_en_carta)
                self.assertEqual(combo.grupo, "Platillos")
                self.assertEqual(combo.orden, orden)
                self.assertTrue(combo.descripcion.startswith('1 ') or combo.descripcion.startswith('2 '))

            promo2 = Menu.objects.get(restaurante=restaurante, nombre='Promo 2 Bao zi')
            self.assertTrue(promo2.activo)
            self.assertTrue(promo2.visible_en_carta)
            self.assertEqual(promo2.grupo, "Colaciones y Extras")
            self.assertEqual(promo2.orden, 1)
            self.assertIn('rellenos iguales o distintos', promo2.descripcion)

            for nombre, orden in (
                ('Promo Consomé + Bao zi', 2),
                ('Promo Consomé + 2 Bao zi', 3),
            ):
                promo = Menu.objects.get(restaurante=restaurante, nombre=nombre)
                self.assertTrue(promo.activo)
                self.assertFalse(promo.visible_en_carta)
                self.assertEqual(promo.grupo, "Colaciones y Extras")
                self.assertEqual(promo.orden, orden)
                self.assertIn('consomé', promo.descripcion.lower())

    def test_backfill_es_idempotente(self):
        self._run_forward()
        estado_1 = list(
            Plato.all_objects.filter(restaurante=self.tenant)
            .order_by('nombre')
            .values_list('nombre', 'descripcion', 'visible_en_carta', 'activo')
        )
        combos_1 = list(
            Menu.all_objects.filter(restaurante=self.tenant)
            .order_by('nombre')
            .values_list('nombre', 'activo', 'visible_en_carta', 'grupo', 'orden', 'descripcion')
        )
        grupos_1 = list(
            Categoria.all_objects.filter(restaurante=self.tenant)
            .order_by('nombre')
            .values_list('nombre', 'grupo')
        )

        self._run_forward()

        self.assertEqual(
            estado_1,
            list(
                Plato.all_objects.filter(restaurante=self.tenant)
                .order_by('nombre')
                .values_list('nombre', 'descripcion', 'visible_en_carta', 'activo')
            ),
        )
        self.assertEqual(
            combos_1,
            list(
                Menu.all_objects.filter(restaurante=self.tenant)
                .order_by('nombre')
                .values_list('nombre', 'activo', 'visible_en_carta', 'grupo', 'orden', 'descripcion')
            ),
        )
        self.assertEqual(
            grupos_1,
            list(
                Categoria.all_objects.filter(restaurante=self.tenant)
                .order_by('nombre')
                .values_list('nombre', 'grupo')
            ),
        )

    def test_backfill_no_mezcla_tenants(self):
        self._run_forward()
        self.assertEqual(
            Plato.all_objects.filter(restaurante=self.tenant).count(),
            Plato.all_objects.filter(restaurante=self.otro_tenant).count(),
        )
        for plato in Plato.all_objects.filter(restaurante=self.tenant):
            self.assertEqual(plato.restaurante_id, self.tenant.id)


class BebidasEnCartaPublicaTests(TestCase):
    """Migración `0037`: bebidas publicadas y placeholder legacy limpiado."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Bebidas", slug="mainch-bebidas")
        cls.otro_tenant = Restaurante.objects.create(
            nombre="Otro Bebidas", slug="otro-tenant-bebidas"
        )

    def _crear_catalogo(self, restaurante):
        bebidas = Categoria.objects.create(
            restaurante=restaurante, nombre="Bebidas", grupo="Otros"
        )
        colaciones = Categoria.objects.create(
            restaurante=restaurante, nombre="Colaciones", grupo="Colaciones y Extras"
        )
        extras = Categoria.objects.create(
            restaurante=restaurante, nombre="Extras", grupo="Colaciones y Extras"
        )

        # Bebidas vendibles: se publican.
        Plato.objects.create(
            restaurante=restaurante, nombre="Bebida Lata", valor=1200,
            categoria=bebidas, descripcion=PLACEHOLDER_LEGACY,
        )
        Plato.objects.create(
            restaurante=restaurante, nombre="Jugo Natural", valor=1500, categoria=bebidas,
        )
        # Bebida archivada: conserva `activo=False` aunque sea de "Bebidas".
        Plato.objects.create(
            restaurante=restaurante, nombre="Bebida Descontinuada", valor=1000,
            categoria=bebidas, activo=False, visible_en_carta=False,
        )
        # Descripción real del dueño con texto parecido: NO se toca.
        Plato.objects.create(
            restaurante=restaurante, nombre="Arroz Chaufán", valor=2500,
            categoria=colaciones, visible_en_carta=False,
            descripcion="Migrado desde base legacy. Con arroz y huevo",
        )
        # Descripción real completamente distinta: NO se toca.
        Plato.objects.create(
            restaurante=restaurante, nombre="Salsa", valor=300, categoria=extras,
            visible_en_carta=False, descripcion="Salsa de soya",
        )

    def setUp(self):
        self._crear_catalogo(self.tenant)
        self._crear_catalogo(self.otro_tenant)

    def _run(self):
        FORWARD_BEBIDAS(import_module('django.apps').apps, None)

    def test_publica_bebidas_y_mueve_grupo(self):
        self._run()
        for restaurante in (self.tenant, self.otro_tenant):
            self.assertEqual(
                Categoria.objects.get(restaurante=restaurante, nombre="Bebidas").grupo,
                "Colaciones y Extras",
            )
            for nombre in ("Bebida Lata", "Jugo Natural"):
                self.assertTrue(
                    Plato.objects.get(restaurante=restaurante, nombre=nombre).visible_en_carta,
                    msg=f"'{nombre}' debe publicarse en la carta.",
                )
            # Archivadas: no se reactivan ni se publican.
            descontinuada = Plato.objects.get(
                restaurante=restaurante, nombre="Bebida Descontinuada"
            )
            self.assertFalse(descontinuada.activo)
            self.assertFalse(descontinuada.visible_en_carta)

    def test_limpia_placeholder_legacy_sin_tocar_descripciones_reales(self):
        self._run()
        for restaurante in (self.tenant, self.otro_tenant):
            self.assertEqual(
                Plato.objects.get(restaurante=restaurante, nombre="Bebida Lata").descripcion,
                "",
            )
            self.assertEqual(
                Plato.objects.get(
                    restaurante=restaurante, nombre="Arroz Chaufán"
                ).descripcion,
                "Migrado desde base legacy. Con arroz y huevo",
                msg="Una descripción real nunca se borra.",
            )
            self.assertEqual(
                Plato.objects.get(restaurante=restaurante, nombre="Salsa").descripcion,
                "Salsa de soya",
            )

    def test_extras_pos_y_consome_siguen_ocultos(self):
        FORWARD(import_module('django.apps').apps, None)
        self._run()
        for restaurante in (self.tenant, self.otro_tenant):
            salsa = Plato.objects.get(restaurante=restaurante, nombre="Salsa")
            self.assertFalse(salsa.visible_en_carta)

    def test_migracion_es_idempotente(self):
        FORWARD(import_module('django.apps').apps, None)
        self._run()
        estado_1 = list(
            Plato.objects.filter(restaurante=self.tenant)
            .order_by('nombre')
            .values_list('nombre', 'descripcion', 'visible_en_carta', 'activo')
        )
        grupos_1 = list(
            Categoria.objects.filter(restaurante=self.tenant)
            .order_by('nombre')
            .values_list('nombre', 'grupo')
        )
        self._run()
        self.assertEqual(
            estado_1,
            list(
                Plato.objects.filter(restaurante=self.tenant)
                .order_by('nombre')
                .values_list('nombre', 'descripcion', 'visible_en_carta', 'activo')
            ),
        )
        self.assertEqual(
            grupos_1,
            list(
                Categoria.objects.filter(restaurante=self.tenant)
                .order_by('nombre')
                .values_list('nombre', 'grupo')
            ),
        )

    def test_no_mezcla_tenants(self):
        self._run()
        for plato in Plato.objects.filter(restaurante=self.tenant):
            self.assertEqual(plato.restaurante_id, self.tenant.id)
        self.assertEqual(
            Plato.objects.filter(restaurante=self.tenant).count(),
            Plato.objects.filter(restaurante=self.otro_tenant).count(),
        )


backfill_nombres = import_module('Menu.migrations.0039_backfill_nombre_publico_y_descripciones')
FORWARD_NOMBRES = backfill_nombres.forward


class NombrePublicoSchemaTests(TestCase):
    """Campo `Plato.nombre_publico`: default vacío y largo máximo."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Nombres", slug="mainch-nombres")

    def test_nombre_publico_default_vacio(self):
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Bao p c v", valor=1500
        )
        self.assertEqual(plato.nombre_publico, "")
        campo = Plato._meta.get_field('nombre_publico')
        self.assertEqual(campo.max_length, 120)
        self.assertTrue(campo.blank)


class AgotadoSchemaTests(TestCase):
    """Campo `agotado`: interruptor diario de "agotado hoy" por tenant."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Agotado", slug="mainch-agotado")

    def test_plato_agotado_default_false(self):
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Arrollado jamon 3u", valor=2500
        )
        self.assertFalse(plato.agotado)
        campo = Plato._meta.get_field('agotado')
        self.assertEqual(campo.default, False)
        self.assertFalse(campo.null)

    def test_menu_agotado_default_false(self):
        combo = Menu.objects.create(
            restaurante=self.tenant, nombre="Promo 2 Bao zi", precio_menus=2500
        )
        self.assertFalse(combo.agotado)
        campo = Menu._meta.get_field('agotado')
        self.assertEqual(campo.default, False)
        self.assertFalse(campo.null)

    def test_agotado_no_altera_visibilidad_ni_nombre(self):
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Bao p c v", valor=1500, agotado=True
        )
        self.assertTrue(plato.agotado)
        # `agotado` es ortogonal a la visibilidad y nunca muta la etiqueta del POS.
        self.assertTrue(plato.visible_en_carta)
        self.assertTrue(plato.activo)
        self.assertEqual(plato.nombre, "Bao p c v")

    def test_migracion_0040_agrega_agotado(self):
        migracion = import_module('Menu.migrations.0040_plato_menu_agotado')
        agregados = {
            (operacion.model_name, operacion.name)
            for operacion in migracion.Migration.operations
        }
        self.assertEqual(
            agregados, {('plato', 'agotado'), ('menu', 'agotado')}
        )


class BackfillNombrePublicoTests(TestCase):
    """Backfill `0039`: nombre público por número/nombre sin tocar `Plato.nombre`."""

    def setUp(self):
        apps = import_module('django.apps').apps
        self.tenant = Restaurante.objects.create(nombre="Mainch NP", slug="mainch-np")
        self.otro = Restaurante.objects.create(nombre="Otro NP", slug="otro-np")
        for restaurante in (self.tenant, self.otro):
            colaciones = Categoria.objects.create(
                restaurante=restaurante, nombre="Colaciones"
            )
            desayunos = Categoria.objects.create(
                restaurante=restaurante, nombre="Desayunos"
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Pollo Diente Dragon", valor=4900,
                categoria=colaciones, numero_carta="1",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Mongoliana Vacuno", valor=4900,
                categoria=colaciones, numero_carta="3.1",
                descripcion="Vacuno salteado c/ arroz chaufán",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Chaumin Especial", valor=5200,
                categoria=colaciones, numero_carta="5",
                descripcion="Fideos salteados con carnes surtidas,",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Bao p c v", valor=1500,
                categoria=desayunos, descripcion="",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Arrollado jamon 3u", valor=3000,
                categoria=desayunos, descripcion="",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Arrollado Jamon 3 unidades", valor=2000,
                categoria=desayunos, descripcion="",
            )
            Plato.objects.create(
                restaurante=restaurante, nombre="Wantán frito 4u", valor=3000,
                categoria=desayunos, descripcion="",
            )
        self.apps = apps
        self.nombres_previos = dict(
            Plato.objects.values_list('id', 'nombre')
        )

    def _run(self):
        FORWARD_NOMBRES(self.apps, None)

    def test_backfill_por_numero_carta(self):
        self._run()
        self.assertEqual(
            Plato.objects.get(restaurante=self.tenant, numero_carta="1").nombre_publico,
            "Colación Pollo con Diente de Dragón",
        )
        self.assertEqual(
            Plato.objects.get(restaurante=self.tenant, numero_carta="3.1").nombre_publico,
            "Colación Carne Mongoliana (Vacuno)",
        )
        self.assertEqual(
            Plato.objects.get(restaurante=self.tenant, numero_carta="5").nombre_publico,
            "Colación Chaumín Especial",
        )

    def test_backfill_por_nombre_crudo_del_pos(self):
        self._run()
        self.assertEqual(
            Plato.objects.get(
                restaurante=self.tenant, nombre="Bao p c v"
            ).nombre_publico,
            "Bao zi (pollo, cerdo o vegetariano)",
        )
        self.assertEqual(
            Plato.objects.get(
                restaurante=self.tenant, nombre="Arrollado jamon 3u"
            ).nombre_publico,
            "Arrollado Jamón Queso (3 unidades)",
        )
        self.assertEqual(
            Plato.objects.get(
                restaurante=self.tenant, nombre="Wantán frito 4u"
            ).nombre_publico,
            "Wantán Frito (4 unidades)",
        )

    def test_backfill_variantes_reales_del_pos(self):
        """Cubre las variantes exactas que hoy publica el POS en producción.

        `Arrollado Jamon 3 unidades` es la etiqueta cruda real del Extra id 30
        de pos.mainch.cl; sin ella la carta publicaba el texto del botón.
        """
        self._run()
        self.assertEqual(
            Plato.objects.get(
                restaurante=self.tenant, nombre="Arrollado Jamon 3 unidades"
            ).nombre_publico,
            "Arrollado Jamón Queso (3 unidades)",
        )

    def test_nunca_modifica_plato_nombre(self):
        self._run()
        self.assertEqual(
            dict(Plato.objects.values_list('id', 'nombre')), self.nombres_previos
        )

    def test_no_pisa_nombre_publico_personalizado(self):
        Plato.objects.filter(
            restaurante=self.tenant, numero_carta="1"
        ).update(nombre_publico="Pollo dragón (edición del dueño)")
        self._run()
        self.assertEqual(
            Plato.objects.get(restaurante=self.tenant, numero_carta="1").nombre_publico,
            "Pollo dragón (edición del dueño)",
        )

    def test_idempotente(self):
        self._run()
        estado_1 = list(
            Plato.objects.order_by('id').values_list(
                'nombre', 'nombre_publico', 'descripcion', 'visible_en_carta', 'activo'
            )
        )
        self._run()
        self.assertEqual(
            estado_1,
            list(
                Plato.objects.order_by('id').values_list(
                    'nombre', 'nombre_publico', 'descripcion', 'visible_en_carta', 'activo'
                )
            ),
        )

    def test_descripciones_mongolianas_y_chaumin(self):
        self._run()
        mongoliana = Plato.objects.get(restaurante=self.tenant, numero_carta="3.1")
        self.assertIn('mongoliano', mongoliana.descripcion.lower())

        chaumin = Plato.objects.get(restaurante=self.tenant, numero_carta="5")
        self.assertTrue(chaumin.descripcion.endswith('sin arroz'))
        self.assertFalse(chaumin.descripcion.rstrip().endswith(','))

    def test_descripcion_existente_correcta_se_preserva(self):
        Plato.objects.filter(
            restaurante=self.tenant, numero_carta="3.1"
        ).update(descripcion="Texto del dueño con mongoliano y sin ají")
        self._run()
        self.assertEqual(
            Plato.objects.get(restaurante=self.tenant, numero_carta="3.1").descripcion,
            "Texto del dueño con mongoliano y sin ají",
        )

    def test_aplica_a_todos_los_tenants(self):
        self._run()
        for restaurante in (self.tenant, self.otro):
            self.assertEqual(
                Plato.objects.get(
                    restaurante=restaurante, numero_carta="1"
                ).nombre_publico,
                "Colación Pollo con Diente de Dragón",
            )
