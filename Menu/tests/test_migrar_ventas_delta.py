"""
Tests del modo incremental (``--delta``) del comando ``migrar_ventas``.

Cubre:
1. ``--delta --dry-run`` no escribe nada.
2. ``--delta`` importa solo el delta real aunque PostgreSQL tenga PKs distintas
   y órdenes nuevas creadas por el POS nuevo, sin tocar el catálogo.
3. Idempotencia: una segunda corrida inserta 0 órdenes y 0 ítems.
4. Seguridad de multiset: duplicados idénticos legítimos se importan una vez.
5. Fail-closed: plato legacy no resuelto -> CommandError sin escrituras.
6. Aislamiento por tenant en el matching de contenido.
"""
import json
import os
import sqlite3
import tempfile
from datetime import date, time
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from Menu.management.commands import migrar_ventas as comando_mod
from Menu.models import (
    Categoria,
    Menu,
    MenuPrecioCanal,
    Orden,
    OrdenItem,
    Plato,
    PlatoPrecioCanal,
    Restaurante,
)

LEGACY_SCHEMA = """
CREATE TABLE Menu_plato (
    id INTEGER PRIMARY KEY,
    nombre VARCHAR(100),
    valor REAL
);
CREATE TABLE Menu_orden (
    id INTEGER PRIMARY KEY,
    cliente VARCHAR(60),
    fecha DATE,
    hora TIME,
    monto_total REAL,
    estado VARCHAR(20),
    tipo_pago VARCHAR(20),
    canal_venta VARCHAR(20),
    descuento REAL,
    observaciones TEXT
);
CREATE TABLE Menu_ordenitem (
    id INTEGER PRIMARY KEY,
    orden_id INTEGER,
    plato_id INTEGER,
    menu_id INTEGER,
    cantidad INTEGER,
    precio REAL
);
"""


class MigrarVentasDeltaTests(TestCase):
    """Pruebas del modo incremental idempotente de migración de ventas."""

    # Nombres de platos del catálogo nuevo usados en los tests.
    PLATO_VERDURAS_CHAUMIN = "colacion chaumin de verduras"
    PLATO_VERDURAS_CHAPSUI = "Colación chapsui de verdura c/arroz"
    PLATO_MONGOLIANA = "Colación Carne Mongoliana"

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.tenant, _ = Restaurante.objects.get_or_create(
            slug="mainch", defaults={"nombre": "Mainch Test"}
        )
        self.tenant2, _ = Restaurante.objects.get_or_create(
            slug="otro", defaults={"nombre": "Otro Tenant"}
        )

        self.categoria = Categoria.objects.create(
            restaurante=self.tenant, nombre="Colaciones", orden=1
        )
        self.plato_verduras_chaumin = Plato.objects.create(
            restaurante=self.tenant,
            nombre=self.PLATO_VERDURAS_CHAUMIN,
            valor=Decimal("5000.00"),
            categoria=self.categoria,
        )
        self.plato_verduras_chapsui = Plato.objects.create(
            restaurante=self.tenant,
            nombre=self.PLATO_VERDURAS_CHAPSUI,
            valor=Decimal("5000.00"),
            categoria=self.categoria,
        )
        self.plato_mongoliana = Plato.objects.create(
            restaurante=self.tenant,
            nombre=self.PLATO_MONGOLIANA,
            valor=Decimal("6500.00"),
            categoria=self.categoria,
        )
        # Precio de canal deliberadamente distinto del valor legacy: el comando
        # debe usar Menu_plato.valor y NUNCA Plato.valor / tier de canal.
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato_mongoliana,
            canal="Delivery",
            precio=Decimal("9900.00"),
        )
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato_mongoliana,
            canal="Local",
            precio=Decimal("7000.00"),
        )
        self.menu_combo = Menu.objects.create(
            restaurante=self.tenant, nombre="Menú para 2 personas",
            precio_menus=Decimal("12000.00"),
        )
        self.menu_combo.platos.add(self.plato_mongoliana)
        MenuPrecioCanal.objects.create(
            restaurante=self.tenant, menu=self.menu_combo, canal="Local",
            precio=Decimal("12000.00"),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _legacy_db(self, ordenes, items, platos=None):
        """
        Crea un SQLite legacy temporal.
        ordenes: lista de tuplas (id, cliente, fecha, hora, total, estado, pago, canal, desc)
        items:   lista de tuplas (id, orden_id, plato_id, menu_id, cantidad, precio)
        """
        ruta = os.path.join(self.tmpdir.name, f"legacy_{len(os.listdir(self.tmpdir.name))}.sqlite3")
        conn = sqlite3.connect(ruta)
        conn.executescript(LEGACY_SCHEMA)
        for pid, nombre, valor in (platos if platos is not None else self._platos_default()):
            conn.execute(
                "INSERT INTO Menu_plato (id, nombre, valor) VALUES (?, ?, ?)",
                (pid, nombre, valor),
            )
        for fila in ordenes:
            conn.execute(
                "INSERT INTO Menu_orden (id, cliente, fecha, hora, monto_total, estado, "
                "tipo_pago, canal_venta, descuento, observaciones) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
                fila,
            )
        for fila in items:
            conn.execute(
                "INSERT INTO Menu_ordenitem (id, orden_id, plato_id, menu_id, cantidad, precio) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                fila,
            )
        conn.commit()
        conn.close()
        return ruta

    @staticmethod
    def _platos_default():
        return [
            (60, "Legacy Pollo", 4500.0),
            (62, "Legacy Mongoliana", 6500.0),
            (68, "B--Menu 6-1 Chaumin", 4800.0),
            (120, "UB--6 Chapsui de Verdura / Arroz", 5200.0),
        ]

    def _run(self, ruta, **extra):
        salida = StringIO()
        call_command(
            "migrar_ventas",
            old_db=ruta,
            tenant_slug=self.tenant.slug,
            stdout=salida,
            stderr=StringIO(),
            **extra,
        )
        return salida.getvalue()

    def _snapshot_catalogo(self, tenant=None):
        tenant = tenant or self.tenant
        return {
            "platos": sorted(
                Plato.all_objects.filter(restaurante=tenant)
                .values_list("pk", "nombre", "valor", "categoria_id", "descripcion")
            ),
            "menus": sorted(
                Menu.objects.filter(restaurante=tenant)
                .values_list("pk", "nombre", "precio_menus")
            ),
            "categorias": sorted(
                Categoria.all_objects.filter(restaurante=tenant)
                .values_list("pk", "nombre", "orden", "activo")
            ),
            "ppc": sorted(
                PlatoPrecioCanal.objects.filter(restaurante=tenant)
                .values_list("pk", "plato_id", "canal", "precio")
            ),
            "mpc": sorted(
                MenuPrecioCanal.objects.filter(restaurante=tenant)
                .values_list("pk", "menu_id", "canal", "precio")
            ),
        }

    def _crear_orden_pg(self, tenant, firma, plato=None, cantidad=1):
        """
        Inserta en PostgreSQL una orden equivalente a una firma legacy
        (simulando la migración histórica donde los PKs fueron reasignados).
        """
        fecha, hora, cliente, estado, total, canal, descuento, tipo_pago = firma
        orden = Orden(
            restaurante=tenant,
            cliente=cliente,
            fecha=fecha,
            hora=hora,
            estado=estado,
            tipo_pago=tipo_pago,
            canal_venta=canal,
            monto_total=total,
            descuento=descuento,
            descuento_promocion=Decimal("0.00"),
            stock_descontado=(estado == Orden.ESTADO_COMPLETADA),
            emitida_por_admin=True,
        )
        # Respeta fecha/hora históricas igual que el comando.
        fecha_field = Orden._meta.get_field("fecha")
        hora_field = Orden._meta.get_field("hora")
        fecha_auto, hora_auto = fecha_field.auto_now_add, hora_field.auto_now_add
        fecha_field.auto_now_add = False
        hora_field.auto_now_add = False
        try:
            orden.save()
        finally:
            fecha_field.auto_now_add = fecha_auto
            hora_field.auto_now_add = hora_auto
        if plato is not None:
            OrdenItem.all_objects.create(
                restaurante=tenant, orden=orden, plato=plato,
                cantidad=cantidad, precio_unitario=Decimal("1000.00"),
            )
        return orden

    @staticmethod
    def _firma(cliente, fecha, hora, total, estado, canal="Local", descuento=0.0,
               tipo_pago="Efectivo"):
        """Construye la firma de contenido tal como la genera el comando."""
        return (
            fecha,
            hora,
            cliente,
            estado,
            Decimal(str(total)).quantize(Decimal("0.01")),
            canal,
            Decimal(str(descuento)).quantize(Decimal("0.01")),
            None if tipo_pago == "No especificado" else tipo_pago,
        )

    # ------------------------------------------------------------------
    # 1. Dry-run
    # ------------------------------------------------------------------
    def test_delta_dry_run_no_escribe_ni_toca_catalogo(self):
        """--delta --dry-run calcula el delta exacto y no escribe ninguna fila."""
        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
                (2, "Beto", "2026-10-01", "13:00:00", 6500.0, "En curso", "No especificado", "Local", 0.0),
            ],
            items=[
                (1, 1, 68, None, 1, 4800.0),
                (2, 2, 62, None, 1, 6500.0),
                (3, 2, 62, None, 2, 6500.0),
            ],
        )
        catalogo_antes = self._snapshot_catalogo()

        salida = self._run(ruta, delta=True, dry_run=True)

        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(OrdenItem.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(self._snapshot_catalogo(), catalogo_antes)
        self.assertIn("DRY-RUN", salida)
        self.assertIn("órdenes delta:         2", salida)
        self.assertIn("ítems delta:           3", salida)

    # ------------------------------------------------------------------
    # 2. Delta real contra PostgreSQL con PKs distintas
    # ------------------------------------------------------------------
    def test_delta_importa_solo_faltantes_preservando_datos_historicos(self):
        """Importa únicamente el delta y preserva fecha/hora/precios legacy."""
        # Órdenes ya migradas históricamente (PKs distintos) + 1 orden nueva del POS.
        self._crear_orden_pg(
            self.tenant,
            self._firma("Ana", date(2026, 10, 1), time(12, 30), 4800.0, "Completada"),
            plato=self.plato_verduras_chaumin,
        )
        orden_pos = Orden.all_objects.create(
            restaurante=self.tenant, cliente="Cliente POS", canal_venta="Local",
            estado=Orden.ESTADO_EN_CURSO, monto_total=Decimal("3000.00"),
        )
        max_pk_antes = Orden.all_objects.order_by("-pk").first().pk
        catalogo_antes = self._snapshot_catalogo()

        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
                (2, "Beto", "2026-10-02", "13:15:00", 6500.0, "Completada", "Tarj. Débito", "Delivery", 500.0),
                (3, "Carla", "2026-10-02", "14:00:00", 4800.0, "En curso", "No especificado", "Local", 0.0),
            ],
            items=[
                (1, 1, 68, None, 1, 4800.0),
                (2, 2, 62, None, 2, 6500.0),
                (3, 2, 120, None, 1, 5200.0),
                (4, 3, 68, None, 1, 4800.0),
            ],
            platos=[
                (62, "Legacy Mongoliana", 6500.0),
                (68, "B--Menu 6-1 Chaumin", 4800.0),
                (120, "UB--6 Chapsui de Verdura / Arroz", 5200.0),
            ],
        )
        manifiesto = os.path.join(self.tmpdir.name, "manifiesto.json")

        self._run(ruta, delta=True, manifest_out=manifiesto)

        # Catálogo intacto (ni un solo campo modificado ni creado).
        self.assertEqual(self._snapshot_catalogo(), catalogo_antes)

        ordenes = Orden.all_objects.filter(restaurante=self.tenant).exclude(pk=orden_pos.pk)
        ordenes = ordenes.exclude(pk__lte=max_pk_antes - 1)
        self.assertEqual(ordenes.count(), 2)
        self.assertNotIn(orden_pos.pk, ordenes.values_list("pk", flat=True))

        beto = Orden.all_objects.get(
            restaurante=self.tenant, cliente="Beto"
        )
        self.assertEqual(beto.fecha, date(2026, 10, 2))
        self.assertEqual(beto.hora, time(13, 15))
        self.assertEqual(beto.monto_total, Decimal("6500.00"))
        self.assertEqual(beto.descuento, Decimal("500.00"))
        self.assertEqual(beto.descuento_promocion, Decimal("0.00"))
        self.assertEqual(beto.tipo_pago, "Tarj. Débito")
        self.assertEqual(beto.canal_venta, "Delivery")
        self.assertEqual(beto.tipo_servicio, "delivery")
        self.assertTrue(beto.stock_descontado)
        self.assertIsNone(beto.turno_id)
        self.assertIsNone(beto.cajero_id)
        self.assertTrue(beto.emitida_por_admin)

        carla = Orden.all_objects.get(restaurante=self.tenant, cliente="Carla")
        self.assertEqual(carla.estado, Orden.ESTADO_EN_CURSO)
        self.assertIsNone(carla.tipo_pago)
        self.assertFalse(carla.stock_descontado)
        self.assertIsNone(carla.fecha_completada)

        # Mapeo de los platos vegetarianos renombrados.
        items_beto = OrdenItem.all_objects.filter(orden=beto)
        self.assertEqual(items_beto.count(), 2)
        item_mongo = items_beto.get(plato=self.plato_mongoliana)
        self.assertEqual(item_mongo.cantidad, 2)
        # Precio unitario = Menu_plato.valor legacy (6500), no el tier de canal (9900).
        self.assertEqual(item_mongo.precio_unitario, Decimal("6500.00"))
        item_verduras = items_beto.get(plato=self.plato_verduras_chapsui)
        self.assertEqual(item_verduras.cantidad, 1)
        self.assertEqual(item_verduras.precio_unitario, Decimal("5200.00"))

        item_carla = OrdenItem.all_objects.get(orden=carla)
        self.assertEqual(item_carla.plato, self.plato_verduras_chaumin)
        self.assertEqual(item_carla.precio_unitario, Decimal("4800.00"))

        with open(manifiesto, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["tenant_slug"], self.tenant.slug)
        self.assertEqual(data["restaurante_id"], self.tenant.pk)
        self.assertEqual(data["old_db"], ruta)
        self.assertTrue(data["migrated_at_utc"])
        self.assertEqual(data["ordenes_creadas"], 2)
        self.assertEqual(sorted(data["orden_ids"]), sorted([beto.pk, carla.pk]))
        self.assertEqual(data["orden_id_min"], min(beto.pk, carla.pk))
        self.assertEqual(data["orden_id_max"], max(beto.pk, carla.pk))
        self.assertEqual(data["items_creados"], 3)
        self.assertEqual(data["totales_por_estado"], {"Completada": 1, "En curso": 1})
        self.assertIsNotNone(data["ordenitem_id_min"])
        self.assertIsNotNone(data["ordenitem_id_max"])

    # ------------------------------------------------------------------
    # 3. Idempotencia
    # ------------------------------------------------------------------
    def test_delta_es_idempotente(self):
        """Una segunda corrida de --delta inserta 0 órdenes y 0 ítems."""
        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
                (2, "Beto", "2026-10-02", "13:15:00", 6500.0, "En curso", "No especificado", "Local", 0.0),
            ],
            items=[
                (1, 1, 68, None, 1, 4800.0),
                (2, 2, 62, None, 1, 6500.0),
            ],
        )
        self._run(ruta, delta=True)
        total_ordenes = Orden.all_objects.filter(restaurante=self.tenant).count()
        total_items = OrdenItem.all_objects.filter(restaurante=self.tenant).count()
        self.assertEqual(total_ordenes, 2)
        self.assertEqual(total_items, 2)

        salida = self._run(ruta, delta=True)

        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant).count(), total_ordenes)
        self.assertEqual(OrdenItem.all_objects.filter(restaurante=self.tenant).count(), total_items)
        self.assertIn("órdenes delta:         0", salida)
        self.assertIn("ítems delta:           0", salida)

    # ------------------------------------------------------------------
    # 4. Duplicados legítimos (multiset, no set)
    # ------------------------------------------------------------------
    def test_delta_respeta_duplicados_identicos_legitimos(self):
        """Dos órdenes idénticas en SQLite con solo 1 en PG -> importa exactamente 1."""
        firma = self._firma("Ana", date(2026, 10, 1), time(12, 30), 4800.0, "Completada")
        self._crear_orden_pg(self.tenant, firma, plato=self.plato_verduras_chaumin)

        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
                (2, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
            ],
            items=[
                (1, 1, 68, None, 1, 4800.0),
                (2, 2, 68, None, 1, 4800.0),
            ],
        )

        self._run(ruta, delta=True)

        ordenes_ana = Orden.all_objects.filter(restaurante=self.tenant, cliente="Ana")
        self.assertEqual(ordenes_ana.count(), 2)
        self.assertEqual(
            OrdenItem.all_objects.filter(restaurante=self.tenant, orden__cliente="Ana").count(), 2
        )

    # ------------------------------------------------------------------
    # 5. Fail-closed
    # ------------------------------------------------------------------
    def test_delta_aborta_sin_escribir_si_hay_plato_no_mapeado(self):
        """Un plato legacy sin entrada en MAPPING aborta sin escrituras parciales."""
        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
            ],
            items=[
                (1, 1, 68, None, 1, 4800.0),
                (2, 1, 9999, None, 1, 4800.0),  # plato_id fuera de MAPPING
            ],
            platos=[(68, "B--Menu 6-1 Chaumin", 4800.0), (9999, "Fantasma", 999.0)],
        )
        catalogo_antes = self._snapshot_catalogo()

        with self.assertRaises(CommandError) as ctx:
            self._run(ruta, delta=True)

        self.assertIn("9999", str(ctx.exception))
        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(OrdenItem.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(self._snapshot_catalogo(), catalogo_antes)

    def test_delta_aborta_si_el_plato_destino_no_existe_en_el_tenant(self):
        """Un plato destino inexistente aborta y no intenta crearlo."""
        self.plato_verduras_chapsui.delete()

        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
            ],
            items=[(1, 1, 120, None, 1, 4800.0)],
        )
        catalogo_antes = self._snapshot_catalogo()

        with self.assertRaises(CommandError) as ctx:
            self._run(ruta, delta=True)

        self.assertIn("120", str(ctx.exception))
        self.assertIn(self.PLATO_VERDURAS_CHAPSUI, str(ctx.exception))
        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(OrdenItem.all_objects.filter(restaurante=self.tenant).count(), 0)
        self.assertEqual(self._snapshot_catalogo(), catalogo_antes)

    def test_delta_aborta_si_falta_el_restaurante(self):
        """Sin restaurante destino el modo estricto aborta y no lo crea."""
        ruta = self._legacy_db(ordenes=[], items=[])
        with self.assertRaises(CommandError):
            call_command(
                "migrar_ventas",
                old_db=ruta,
                tenant_slug="inexistente",
                delta=True,
                stdout=StringIO(),
                stderr=StringIO(),
            )
        self.assertFalse(Restaurante.objects.filter(slug="inexistente").exists())

    # ------------------------------------------------------------------
    # 6. Aislamiento por tenant
    # ------------------------------------------------------------------
    def test_delta_no_confunde_ordenes_de_otro_tenant(self):
        """Órdenes idénticas en otro tenant no consumen el multiset del tenant 1."""
        firma = self._firma("Ana", date(2026, 10, 1), time(12, 30), 4800.0, "Completada")
        self._crear_orden_pg(self.tenant2, firma)

        ruta = self._legacy_db(
            ordenes=[
                (1, "Ana", "2026-10-01", "12:30:00", 4800.0, "Completada", "Efectivo", "Local", 0.0),
            ],
            items=[(1, 1, 68, None, 1, 4800.0)],
        )

        self._run(ruta, delta=True)

        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant, cliente="Ana").count(), 1
        )
        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant2, cliente="Ana").count(), 1
        )
        self.assertEqual(
            OrdenItem.all_objects.filter(restaurante=self.tenant).count(), 1
        )
        self.assertEqual(
            OrdenItem.all_objects.filter(restaurante=self.tenant2).count(), 0
        )


class MigrarVentasMappingTests(TestCase):
    """El MAPPING debe apuntar a los platos vegetarianos renombrados del catálogo."""

    def test_mapeo_platos_vegetarianos_renombrados(self):
        self.assertEqual(comando_mod.MAPPING[68], ("plato", "colacion chaumin de verduras"))
        self.assertEqual(comando_mod.MAPPING[69], ("plato", "Colación chapsui de verdura c/arroz"))
        self.assertEqual(comando_mod.MAPPING[120], ("plato", "Colación chapsui de verdura c/arroz"))


class MigrarVentasImportacionCompletaTests(TestCase):
    """Compatibilidad hacia atrás del modo de importación completa (sin --delta)."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tenant, _ = Restaurante.objects.get_or_create(
            slug="mainch", defaults={"nombre": "Mainch Test"}
        )
        self.tenant2, _ = Restaurante.objects.get_or_create(
            slug="otro", defaults={"nombre": "Otro Tenant"}
        )
        self.plato, _ = Plato.objects.get_or_create(
            restaurante=self.tenant, nombre="Bebida Coca-Cola Lata",
            defaults={"valor": Decimal("1200.00")},
        )

    def test_importacion_completa_sigue_creando_catalogo(self):
        ruta = os.path.join(self.tmpdir.name, "legacy_full.sqlite3")
        conn = sqlite3.connect(ruta)
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO Menu_plato (id, nombre, valor) VALUES (76, 'Coca', 1100.0)")
        conn.execute(
            "INSERT INTO Menu_orden (id, cliente, fecha, hora, monto_total, estado, "
            "tipo_pago, canal_venta, descuento, observaciones) VALUES "
            "(1, 'Ana', '2026-10-01', '12:00:00', 1100.0, 'Completada', 'Efectivo', 'Local', 0.0, '')"
        )
        conn.execute(
            "INSERT INTO Menu_ordenitem (id, orden_id, plato_id, menu_id, cantidad, precio) "
            "VALUES (1, 1, 76, NULL, 1, 1100.0)"
        )
        conn.commit()
        conn.close()

        call_command(
            "migrar_ventas", old_db=ruta, tenant_slug=self.tenant.slug,
            stdout=StringIO(), stderr=StringIO(),
        )

        # El plato de categoría 'nuevo' ya existía: no se duplica.
        self.assertEqual(
            Plato.all_objects.filter(
                restaurante=self.tenant, nombre="Bebida Coca-Cola Lata"
            ).count(),
            1,
        )
        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant).count(), 1)
        item = OrdenItem.all_objects.get(restaurante=self.tenant)
        self.assertEqual(item.plato, self.plato)
        self.assertEqual(item.precio_unitario, Decimal("1100.00"))
