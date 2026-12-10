"""
Management command: migrar_ventas
Migra las ventas históricas de la base antigua (MainchApp legacy SQLite) a la
base multi-tenant actual: Orden y OrdenItem, mapeando los platos legacy a los
nuevos platos/combos del catálogo migrado.

- Preserva monto_total, descuento, fecha, hora, estado, canal y tipo de pago.
- Reconstruye precio_unitario desde el valor del plato legacy.
- Los turnos legacy (franjas horarias) NO se mapean: se marca emitida_por_admin=True.
- Platos legacy sin equivalente (bebidas, salsas, etc.) se crean como nuevos platos
  SOLO en el modo importación completa (nunca con --delta / --no-create-catalog).

Modos:
- Importación completa (histórico): requiere que el tenant no tenga órdenes
  (o --force) y crea el catálogo faltante.
- ``--delta``: migración incremental idempotente. Deduplica por multiset de
  contenido (``collections.Counter``) contra las órdenes ya presentes en
  PostgreSQL, nunca modifica el catálogo (Plato/Menu/Categoria/PreciosCanal) y
  aborta ruidosamente si algún ítem del delta referencia un plato legacy sin
  mapeo o un plato/menú inexistente en el catálogo del tenant.
- ``--dry-run``: calcula y valida todo, imprime el resumen y no escribe nada.
"""
import json
import os
import sqlite3
from collections import Counter
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, ROUND_HALF_UP

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from Menu.models import Categoria, Menu, Orden, OrdenItem, Plato, Restaurante

OLD_DB_DEFAULT = (
    "/Users/chuanzhiqiu/Desktop/untitled folder/mbd/Proyecto final/"
    "MainchApp/MainchApp/_internal/db.sqlite3"
)

# Mapeo old_plato_id -> (tipo, destino)
#   tipo:     'plato' | 'menu' | 'nuevo'
#   - 'plato'  -> nombre del nuevo Plato existente
#   - 'menu'   -> nombre del nuevo Menú (combo) existente
#   - 'nuevo'  -> (nombre, categoria, precio) para crear un Plato nuevo
#                 (solo en importación completa; en --delta se busca por nombre
#                 en el catálogo existente y se aborta si no existe)
MAPPING = {
    53: ("nuevo", ("Salsa", "Extras", "200")),
    54: ("plato", "Arrollado Primavera (3 unidades)"),
    55: ("plato", "Arrollado Jamón Queso (3 unidades)"),
    56: ("plato", "Arrollado Primavera (6 unidades)"),
    57: ("plato", "Wantán Frito (8 unidades)"),
    58: ("plato", "Arrollado Jamón Queso (6 unidades)"),
    59: ("plato", "Wantán Frito (4 unidades)"),
    60: ("plato", "Colación Pollo con Diente de Dragón"),
    61: ("plato", "Colación Pollo Piña"),
    62: ("plato", "Colación Carne Mongoliana"),
    63: ("plato", "Colación Carne Mongoliana"),
    64: ("plato", "Colación Carne Mongoliana (solo cerdo)"),
    65: ("plato", "Colación Carne Mongoliana"),
    66: ("plato", "Colación Chapsui Especial"),
    67: ("plato", "Colación Chaumín Especial"),
    # Legacy "B--Menu 6-1 Chaumin" -> vegetariano renombrado en el catálogo nuevo.
    68: ("plato", "colacion chaumin de verduras"),
    # Legacy "B--Menu 6-2 Arroz" -> vegetariano renombrado en el catálogo nuevo.
    69: ("plato", "Colación chapsui de verdura c/arroz"),
    70: ("plato", "Colación Chaumín Mongoliano"),
    71: ("plato", "Colación Chaumín Mongoliano"),
    72: ("plato", "Colación Chaumín Mongoliano (solo cerdo)"),
    73: ("plato", "Colación Chaumín Mongoliano"),
    74: ("plato", "Colación Pollo Keitén"),
    75: ("plato", "Colación Cerdo Tausi"),
    76: ("nuevo", ("Bebida Coca-Cola Lata", "Bebidas", "1200")),
    77: ("nuevo", ("Bebida Coca-Cola Zero Lata", "Bebidas", "1200")),
    78: ("nuevo", ("Bebida Sprite Lata", "Bebidas", "1200")),
    79: ("nuevo", ("Bebida Fanta Lata", "Bebidas", "1200")),
    83: ("nuevo", ("Bebida Vital", "Bebidas", "1000")),
    84: ("plato", "Arroz Blanco"),
    85: ("plato", "Arroz Chaufán"),
    86: ("plato", "Arroz Especial"),
    87: ("plato", "Chaumín Especial"),
    88: ("plato", "Chapsui de Verduras"),
    89: ("plato", "Chaumín de Verduras"),
    90: ("plato", "Chapsui de Pollo"),
    91: ("plato", "Pollo Tausi"),
    92: ("plato", "Pollo Piña"),
    93: ("plato", "Pollo Keitén"),
    94: ("plato", "Cerdo al Ajo"),
    95: ("plato", "Cerdo Tausi"),
    96: ("plato", "Carne Mongoliana"),
    97: ("plato", "Carne Tausi"),
    98: ("plato", "Chapsui de Carne"),
    99: ("plato", "Chapsui Especial"),
    100: ("plato", "Fuyón Especial"),
    101: ("plato", "Especial Mainch"),
    102: ("menu", "Menú para 2 personas"),
    103: ("menu", "Menú para 3 personas"),
    104: ("menu", "Menú para 4 personas"),
    105: ("menu", "Menú para 6 personas"),
    106: ("nuevo", ("Jugo 400cc", "Bebidas", "1500")),
    107: ("nuevo", ("Bebida Coca-Cola 1L", "Bebidas", "1800")),
    108: ("nuevo", ("Bebida Monster", "Bebidas", "2000")),
    110: ("plato", "Arrollado Primavera (6 unidades)"),
    111: ("plato", "Arrollado Jamón Queso (6 unidades)"),
    112: ("plato", "Wantán Frito (8 unidades)"),
    113: ("plato", "Colación Pollo con Diente de Dragón"),
    114: ("plato", "Colación Pollo Piña"),
    115: ("plato", "Colación Carne Mongoliana"),
    116: ("plato", "Colación Carne Mongoliana"),
    117: ("plato", "Colación Carne Mongoliana (solo cerdo)"),
    118: ("plato", "Colación Carne Mongoliana"),
    119: ("plato", "Colación Chapsui Especial"),
    # Legacy "UB--6 Chapsui de  Verdura / Arroz" -> vegetariano renombrado.
    120: ("plato", "Colación chapsui de verdura c/arroz"),
    121: ("plato", "Colación Chaumín Mongoliano"),
    122: ("plato", "Arroz Blanco"),
    123: ("plato", "Arroz Chaufán"),
    124: ("plato", "Arroz Especial"),
    125: ("plato", "Chapsui de Verduras"),
    126: ("plato", "Chaumín de Verduras"),
    127: ("plato", "Chapsui de Pollo"),
    128: ("plato", "Pollo Keitén"),
    129: ("plato", "Pollo Piña"),
    130: ("plato", "Pollo Tausi"),
    131: ("plato", "Cerdo al Ajo"),
    132: ("plato", "Cerdo Tausi"),
    133: ("plato", "Carne Mongoliana"),
    134: ("plato", "Chapsui de Carne"),
    135: ("plato", "Carne Tausi"),
    136: ("plato", "Chaumín Especial"),
    137: ("plato", "Chapsui Especial"),
    138: ("plato", "Especial Mainch"),
    139: ("plato", "Fuyón Especial"),
    140: ("menu", "Menú para 2 personas"),
    141: ("menu", "Menú para 3 personas"),
    142: ("menu", "Menú para 4 personas"),
    143: ("menu", "Menú para 6 personas"),
    144: ("nuevo", ("Bebida Coca-Cola Lata", "Bebidas", "1200")),
    145: ("nuevo", ("Bebida Coca-Cola Zero Lata", "Bebidas", "1200")),
    146: ("nuevo", ("Bebida Fanta Lata", "Bebidas", "1200")),
    147: ("nuevo", ("Bebida Sprite Lata", "Bebidas", "1200")),
    149: ("plato", "Carne Mongoliana"),
    150: ("plato", "Carne Mongoliana"),
    151: ("plato", "Carne Mongoliana"),
    152: ("nuevo", ("Vaso Plástico", "Extras", "50")),
    153: ("plato", "Colación Pollo con Diente de Dragón"),
    154: ("plato", "Colación Pollo con Diente de Dragón"),
    155: ("nuevo", ("Menú Junaeb", "Extras", "2350")),
    157: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    158: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    159: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    160: ("plato", "Colación Cerdo Mongoliano + Papas Fritas"),
    161: ("plato", "Papa Sola"),
    162: ("nuevo", ("Extra", "Extras", "1500")),
    164: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    165: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    166: ("plato", "Colación Carne Mongoliana + Papas Fritas"),
    167: ("plato", "Colación Cerdo Mongoliano + Papas Fritas"),
    168: ("plato", "Bao zi (pollo, cerdo o vegetariano)"),
    169: ("menu", "Promo 2 Bao zi"),
    170: ("plato", "Consomé de Pollo"),
    171: ("menu", "Promo Consomé + Bao zi"),
    172: ("menu", "Promo Consomé + 2 Bao zi"),
    173: ("nuevo", ("Bebida Coca-Cola 1L", "Bebidas", "1800")),
    174: ("menu", "Promo 2 Bao zi"),
    175: ("plato", "Bao zi (pollo, cerdo o vegetariano)"),
    177: ("plato", "Colación Pollo con Diente de Dragón"),
}

BATCH = 1000

ORDEN_COLUMNS = (
    "id, cliente, estado, fecha, hora, monto_total, descuento, canal_venta, tipo_pago"
)
ITEM_COLUMNS = "id, orden_id, plato_id, menu_id, cantidad"


def _dec(value):
    if value is None:
        return Decimal("0.00")
    return Decimal(str(round(float(value), 2))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _split_dt(fecha, hora):
    """Reconstruye el datetime legacy igual que la migración histórica."""
    return datetime.fromisoformat(f"{fecha}T{hora}")


def _normalizar_tipo_pago(tipo_pago):
    if tipo_pago == "No especificado":
        return None
    return tipo_pago


def orden_firma(fecha, hora, cliente, estado, monto_total, canal_venta, descuento, tipo_pago):
    """
    Firma de contenido de una orden para deduplicación por multiset.

    No incluye el PK: los IDs legacy y los de PostgreSQL no son comparables
    (la migración histórica usó bulk_create y reasignó PKs).
    """
    return (
        fecha,
        hora,
        cliente,
        estado,
        monto_total,
        canal_venta,
        descuento,
        _normalizar_tipo_pago(tipo_pago),
    )


class Command(BaseCommand):
    help = "Migra las ventas históricas (Orden/OrdenItem) desde la base legacy SQLite."

    def add_arguments(self, parser):
        parser.add_argument("--old-db", default=OLD_DB_DEFAULT, help="Ruta al db.sqlite3 legacy.")
        parser.add_argument("--tenant-slug", default="mainch", help="Slug del restaurante destino.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Permite re-ejecutar aunque ya existan órdenes (¡duplicará datos!).",
        )
        parser.add_argument(
            "--delta",
            action="store_true",
            help="Modo incremental idempotente: importa solo las órdenes legacy ausentes "
                 "en PostgreSQL y nunca crea ni modifica el catálogo.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Calcula, valida e imprime el resumen sin escribir nada en la base destino.",
        )
        parser.add_argument(
            "--no-create-catalog",
            action="store_true",
            help="Prohíbe crear/modificar Restaurante, Categoria, Plato, Menu o precios de canal.",
        )
        parser.add_argument(
            "--manifest-out",
            default="",
            help="Ruta donde escribir un manifiesto JSON de rollback tras el commit.",
        )

    # ------------------------------------------------------------------
    # Hooks de testabilidad (permiten usar SQLite en memoria en los tests)
    # ------------------------------------------------------------------
    def get_dest_connection(self):
        from django.db import connection

        return connection

    def get_legacy_connection(self, ruta):
        if not os.path.exists(ruta):
            raise CommandError(f"No se encontró la base legacy: {ruta}")
        conn = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------------
    def handle(self, *args, **options):
        self.old_db = options["old_db"]
        self.tenant_slug = options["tenant_slug"]
        self.delta = bool(options["delta"])
        self.dry_run = bool(options["dry_run"])
        self.manifest_out = options["manifest_out"] or ""
        self.strict_catalog = self.delta or bool(options["no_create_catalog"])

        conn = self.get_legacy_connection(self.old_db)
        try:
            self._run(conn, options)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    def _run(self, conn, options):
        restaurante = self._resolver_restaurante()

        ya_existen = Orden.all_objects.filter(restaurante=restaurante).exists()
        if ya_existen and not self.delta and not options["force"]:
            raise CommandError(
                "Ya existen órdenes para este tenant. Use --delta para un incremental "
                "idempotente o --force solo si desea duplicar."
            )

        old_platos = {
            r["id"]: float(r["valor"]) for r in conn.execute("SELECT id, valor FROM Menu_plato")
        }

        # Catálogo del tenant: solo lectura en modo estricto.
        plato_por_nombre = {p.nombre: p for p in Plato.all_objects.filter(restaurante=restaurante)}
        menu_por_nombre = {m.nombre: m for m in Menu.objects.filter(restaurante=restaurante)}

        resolved, no_mapeados = self._resolver_mapeo(
            restaurante, plato_por_nombre, menu_por_nombre
        )

        ordenes = self._leer_ordenes(conn)
        items = self._leer_items(conn)

        existentes = list(
            Orden.all_objects.filter(restaurante=restaurante).values_list(
                "fecha", "hora", "cliente", "estado", "monto_total",
                "canal_venta", "descuento", "tipo_pago",
            )
        )
        existentes_counter = Counter(
            orden_firma(f, h, c, e, m, cv, d, tp) for (f, h, c, e, m, cv, d, tp) in existentes
        )

        delta_ordenes = []
        ya_presentes = 0
        for fila in ordenes:
            dt = _split_dt(fila["fecha"], fila["hora"])
            firma = orden_firma(
                dt.date(),
                dt.time(),
                fila["cliente"],
                fila["estado"],
                _dec(fila["monto_total"]),
                fila["canal_venta"],
                _dec(fila["descuento"]),
                fila["tipo_pago"],
            )
            if existentes_counter[firma] > 0:
                existentes_counter[firma] -= 1
                ya_presentes += 1
            else:
                delta_ordenes.append(fila)

        delta_ids = {fila["id"] for fila in delta_ordenes}
        delta_items = [r for r in items if r["orden_id"] in delta_ids]

        # Validación fail-closed ANTES de abrir cualquier transacción de escritura.
        self._validar_delta_items(delta_items, resolved)
        if no_mapeados:
            self.stdout.write(self.style.WARNING(
                f"Platos legacy sin mapear (sus ítems se omitirán): {no_mapeados}"
            ))

        resumen = self._construir_resumen(
            ordenes, ya_presentes, delta_ordenes, delta_items, items, restaurante
        )
        self._imprimir_resumen(resumen)

        if self.dry_run:
            self.stdout.write(self.style.WARNING(
                "DRY-RUN: no se escribió nada en la base destino."
            ))
            return

        self._escribir(restaurante, delta_ordenes, delta_items, resolved, old_platos)

    # ------------------------------------------------------------------
    def _resolver_restaurante(self):
        qs = Restaurante.objects.filter(slug=self.tenant_slug)
        if self.strict_catalog:
            restaurante = qs.first()
            if restaurante is None:
                raise CommandError(
                    f"No existe el restaurante con slug '{self.tenant_slug}' "
                    "(modo estricto: no se crea catálogo ni tenant)."
                )
            return restaurante
        return Restaurante.objects.get_or_create(
            slug=self.tenant_slug,
            defaults={"nombre": "Mainch", "direccion": "Valparaíso, Chile"},
        )[0]

    def _resolver_mapeo(self, restaurante, plato_por_nombre, menu_por_nombre):
        """Traduce MAPPING a objetos del catálogo del tenant."""
        resolved = {}
        no_mapeados = []

        if self.strict_catalog:
            for old_id, (tipo, destino) in sorted(MAPPING.items()):
                if tipo == "plato":
                    obj = plato_por_nombre.get(destino)
                elif tipo == "menu":
                    obj = menu_por_nombre.get(destino)
                else:  # 'nuevo' en modo estricto: buscar por nombre, nunca crear
                    obj = plato_por_nombre.get(destino[0])
                if obj is None:
                    no_mapeados.append(old_id)
                else:
                    resolved[old_id] = (tipo, obj)
            return resolved, no_mapeados

        # --- Importación completa histórica (crea catálogo faltante) ---
        categorias = {c.nombre: c for c in Categoria.objects.filter(restaurante=restaurante)}
        nuevos_creados = 0
        for old_id, (tipo, destino) in sorted(MAPPING.items()):
            obj = None
            if tipo == "plato":
                obj = plato_por_nombre.get(destino)
            elif tipo == "menu":
                obj = menu_por_nombre.get(destino)
            elif tipo == "nuevo":
                nombre, cat_nombre, precio = destino
                cat = categorias.get(cat_nombre)
                if cat is None:
                    cat, _ = Categoria.objects.get_or_create(
                        restaurante=restaurante, nombre=cat_nombre,
                        defaults={"orden": 99, "activo": True},
                    )
                    categorias[cat_nombre] = cat
                obj, created = Plato.objects.get_or_create(
                    restaurante=restaurante, nombre=nombre,
                    defaults={
                        "valor": Decimal(str(precio)),
                        "categoria": cat,
                        "descripcion": "Migrado desde base legacy.",
                    },
                )
                if created:
                    nuevos_creados += 1
                plato_por_nombre.setdefault(nombre, obj)
            if obj is None:
                no_mapeados.append(old_id)
            else:
                resolved[old_id] = (tipo, obj)

        self.stdout.write(f"Nuevos platos creados (bebidas/extras): {nuevos_creados}")
        return resolved, no_mapeados

    # ------------------------------------------------------------------
    def _leer_ordenes(self, conn):
        return [
            dict(r)
            for r in conn.execute(
                f"SELECT {ORDEN_COLUMNS} FROM Menu_orden ORDER BY id"
            )
        ]

    def _leer_items(self, conn):
        return [
            dict(r)
            for r in conn.execute(
                f"SELECT {ITEM_COLUMNS} FROM Menu_ordenitem ORDER BY id"
            )
        ]

    # ------------------------------------------------------------------
    def _validar_delta_items(self, delta_items, resolved):
        """
        Aborta si algún ítem del delta no puede resolverse a un plato/menú del
        catálogo del tenant. Sin omisiones silenciosas en modo incremental.
        """
        sin_mapeo = set()
        destino_inexistente = set()
        for r in delta_items:
            old_plato_id = r["plato_id"]
            if old_plato_id is None:
                sin_mapeo.add(old_plato_id)
                continue
            if old_plato_id not in MAPPING:
                sin_mapeo.add(old_plato_id)
                continue
            if old_plato_id not in resolved:
                destino_inexistente.add(old_plato_id)
                continue

        if sin_mapeo or destino_inexistente:
            detalles = []
            for old_id in sorted(sin_mapeo, key=lambda v: (v is None, v)):
                detalles.append(f"  - plato_id legacy {old_id}: sin entrada en MAPPING")
            for old_id in sorted(destino_inexistente):
                tipo, destino = MAPPING[old_id]
                nombre = destino[0] if tipo == "nuevo" else destino
                tipo_txt = "Menú" if tipo == "menu" else "Plato"
                detalles.append(
                    f"  - plato_id legacy {old_id}: {tipo_txt} destino '{nombre}' "
                    "no existe en el catálogo del tenant"
                )
            raise CommandError(
                "Migración delta abortada: ítems del delta con platos no resueltos "
                f"({len(delta_items)} ítems delta revisados).\n" + "\n".join(detalles)
            )

    # ------------------------------------------------------------------
    def _construir_resumen(self, ordenes, ya_presentes, delta_ordenes, delta_items, items, restaurante):
        total_ordenes_legacy = len(ordenes)
        por_estado = Counter()
        suma_total = Decimal("0.00")
        for fila in delta_ordenes:
            por_estado[fila["estado"]] += 1
            suma_total += _dec(fila["monto_total"])

        return {
            "tenant_slug": restaurante.slug,
            "restaurante_id": restaurante.pk,
            "legacy_ordenes": total_ordenes_legacy,
            "legacy_items": len(items),
            "ya_presentes": ya_presentes,
            "delta_ordenes": len(delta_ordenes),
            "delta_items": len(delta_items),
            "delta_por_estado": dict(por_estado),
            "delta_monto_total": suma_total,
            "no_resueltos": 0,
        }

    def _imprimir_resumen(self, resumen):
        estilo = self.style.MIGRATE_HEADING
        self.stdout.write(estilo("Resumen de migración de ventas"))
        self.stdout.write(f"  tenant:                {resumen['tenant_slug']} (id={resumen['restaurante_id']})")
        self.stdout.write(f"  órdenes legacy leídas: {resumen['legacy_ordenes']}")
        self.stdout.write(f"  ítems legacy leídos:   {resumen['legacy_items']}")
        self.stdout.write(f"  ya presentes en PG:    {resumen['ya_presentes']}")
        self.stdout.write(f"  órdenes delta:         {resumen['delta_ordenes']}")
        self.stdout.write(f"    por estado:          {resumen['delta_por_estado']}")
        self.stdout.write(f"    monto_total suma:    {resumen['delta_monto_total']}")
        self.stdout.write(f"  ítems delta:           {resumen['delta_items']}")
        self.stdout.write(f"  platos no resueltos:   {resumen['no_resueltos']}")

    # ------------------------------------------------------------------
    def _escribir(self, restaurante, delta_ordenes, delta_items, resolved, old_platos):
        fecha_field = Orden._meta.get_field("fecha")
        hora_field = Orden._meta.get_field("hora")
        fecha_auto, hora_auto = fecha_field.auto_now_add, hora_field.auto_now_add
        fecha_field.auto_now_add = False
        hora_field.auto_now_add = False

        orden_ids = []
        items_creados = 0
        items_por_orden_legacy = {}
        for r in delta_items:
            items_por_orden_legacy.setdefault(r["orden_id"], []).append(r)

        try:
            with transaction.atomic(using=self.get_dest_connection().alias):
                lote = []
                old_ids = []
                for r in delta_ordenes:
                    dt = _split_dt(r["fecha"], r["hora"])
                    estado = r["estado"]
                    lote.append(Orden(
                        restaurante=restaurante,
                        cliente=r["cliente"],
                        fecha=dt.date(),
                        hora=dt.time(),
                        estado=estado,
                        tipo_pago=_normalizar_tipo_pago(r["tipo_pago"]),
                        canal_venta=r["canal_venta"],
                        tipo_servicio="delivery" if r["canal_venta"] == "Delivery" else "mostrador",
                        monto_total=_dec(r["monto_total"]),
                        descuento=_dec(r["descuento"]),
                        descuento_promocion=Decimal("0.00"),
                        stock_descontado=(estado == Orden.ESTADO_COMPLETADA),
                        fecha_completada=(
                            timezone.make_aware(dt) if estado == Orden.ESTADO_COMPLETADA else None
                        ),
                        emitida_por_admin=True,
                    ))
                    old_ids.append(r["id"])

                Orden.objects.bulk_create(lote, batch_size=BATCH)
                orden_id_map = {}
                for old_id, orden in zip(old_ids, lote):
                    orden_id_map[old_id] = orden.pk
                    orden_ids.append(orden.pk)

                lote_items = []
                for old_id in old_ids:
                    for r in items_por_orden_legacy.get(old_id, ()):
                        tipo, obj = resolved[r["plato_id"]]
                        lote_items.append(OrdenItem(
                            restaurante=restaurante,
                            orden_id=orden_id_map[old_id],
                            plato=obj if tipo != "menu" else None,
                            menu=obj if tipo == "menu" else None,
                            cantidad=r["cantidad"] or 1,
                            precio_unitario=_dec(old_platos.get(r["plato_id"], 0)),
                        ))
                if lote_items:
                    OrdenItem.objects.bulk_create(lote_items, batch_size=BATCH)
                items_creados = len(lote_items)
        finally:
            fecha_field.auto_now_add = fecha_auto
            hora_field.auto_now_add = hora_auto

        self.stdout.write(self.style.SUCCESS(f"Órdenes migradas: {len(orden_ids)}"))
        self.stdout.write(self.style.SUCCESS(f"Ítems migrados: {items_creados}"))

        if self.manifest_out:
            self._escribir_manifiesto(restaurante, delta_ordenes, orden_ids, items_creados)

        self.stdout.write(self.style.SUCCESS("Migración de ventas completada."))

    # ------------------------------------------------------------------
    def _escribir_manifiesto(self, restaurante, delta_ordenes, orden_ids, items_creados):
        por_estado = Counter()
        for r in delta_ordenes:
            por_estado[r["estado"]] += 1

        ordenitem_qs = OrdenItem.all_objects.filter(orden_id__in=orden_ids)
        item_min = ordenitem_qs.order_by("pk").values_list("pk", flat=True).first() if orden_ids else None
        item_max = ordenitem_qs.order_by("-pk").values_list("pk", flat=True).first() if orden_ids else None

        manifiesto = {
            "tenant_slug": restaurante.slug,
            "restaurante_id": restaurante.pk,
            "old_db": self.old_db,
            "migrated_at_utc": datetime.now(dt_timezone.utc).isoformat(),
            "ordenes_creadas": len(orden_ids),
            "orden_id_min": min(orden_ids) if orden_ids else None,
            "orden_id_max": max(orden_ids) if orden_ids else None,
            "orden_ids": orden_ids,
            "items_creados": items_creados,
            "ordenitem_id_min": item_min,
            "ordenitem_id_max": item_max,
            "totales_por_estado": dict(por_estado),
        }

        ruta = os.path.abspath(self.manifest_out)
        directorio = os.path.dirname(ruta)
        if directorio:
            os.makedirs(directorio, exist_ok=True)
        with open(ruta, "w", encoding="utf-8") as fh:
            json.dump(manifiesto, fh, indent=2, ensure_ascii=False, default=str)
        self.stdout.write(self.style.SUCCESS(f"Manifiesto de rollback: {ruta}"))
