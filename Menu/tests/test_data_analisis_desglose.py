"""
Pruebas del Desglose del Total del Período (CLP) del panel Data Análisis.

Cubre:
1. Reconciliación exacta con Decimal de los 4 desgloses del período
   (pagos, canales, diario y conciliación de descuentos).
2. Modelo híbrido ``Orden.tipo_pago`` + filas ``Pago`` (pagos divididos,
   reparto proporcional con residuo de 1 centavo, propinas, orden en $0).
3. Estados excluidos, rango de fechas y aislamiento multi-tenant estricto.
4. Período vacío y fallback ante fecha inválida (sin 500).
5. RBAC: anónimos y sesión de caja Nivel 1 redirigidos a /login_admin/.
6. Plantilla, JSON para Chart.js y seguridad JS (sin ``?.`` ni ``??``) para Opera.
"""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from Menu.models import Cajero, Menu, Orden, OrdenItem, Pago, Plato, Restaurante


class DesgloseBaseTestCase(TestCase):
    """Utilidades compartidas por las suites del desglose del período."""

    def setUp(self):
        self.tenant = Restaurante.objects.create(
            nombre="Analisis Tenant A", slug="analisis-tenant-a"
        )
        self.otro = Restaurante.objects.create(
            nombre="Analisis Tenant B", slug="analisis-tenant-b"
        )
        self.hoy = timezone.localdate()
        self.ayer = self.hoy - timedelta(days=1)
        self.antier = self.hoy - timedelta(days=2)
        # Fuera de cualquier rango de pruebas (±30 días del panel).
        self.fuera_rango = self.hoy - timedelta(days=90)

        self.admin = User.objects.create_superuser(
            username="analisis_admin",
            password="password123",
            email="analisis@test.cl",
        )
        self.client.login(username="analisis_admin", password="password123")
        # Sesión de restaurante explícita: el middleware fija el tenant activo.
        self.activar_sesion(self.tenant)

    # ------------------------------------------------------------------ helpers
    def activar_sesion(self, tenant):
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        for key in ("cajero_id", "turno_id", "cajero_bloqueado"):
            session.pop(key, None)
        session.save()

    def crear_orden(
        self,
        tipo_pago="Efectivo",
        monto="1000.00",
        estado=Orden.ESTADO_COMPLETADA,
        tenant=None,
        fecha=None,
        canal_venta=Orden.CANAL_LOCAL,
        descuento="0.00",
        descuento_promocion="0.00",
    ):
        orden = Orden.objects.create(
            restaurante=tenant or self.tenant,
            cliente="Cliente Analisis",
            tipo_pago=tipo_pago,
            canal_venta=canal_venta,
            estado=estado,
            monto_total=Decimal(str(monto)),
            descuento=Decimal(str(descuento)),
            descuento_promocion=Decimal(str(descuento_promocion)),
        )
        # `fecha` es auto_now_add: se sobreescribe por UPDATE para simular días previos.
        if fecha is not None:
            Orden.objects.filter(pk=orden.pk).update(fecha=fecha)
            orden.refresh_from_db()
        return orden

    def crear_pago(self, orden, metodo, monto, propina="0.00"):
        return Pago.all_objects.create(
            restaurante=orden.restaurante,
            orden=orden,
            metodo_pago=metodo,
            monto=Decimal(str(monto)),
            propina=Decimal(str(propina)),
        )

    def url(self, tenant=None):
        return f"/r/{(tenant or self.tenant).slug}/analisis/"

    def url_rango(self, inicio, fin, tenant=None):
        return self.url(tenant) + "?fecha_inicio=%s&fecha_fin=%s" % (
            inicio.isoformat(),
            fin.isoformat(),
        )

    # ------------------------------------------------------------ reconciliación
    def assertReconciliacionExacta(self, ctx):
        """Cada desglose suma exactamente el total del período (Decimal, al centavo)."""
        total = ctx["total_periodo_clp"]
        self.assertIsInstance(total, Decimal)

        pagos = ctx["desglose_pagos"]
        canales = ctx["desglose_canales"]
        diario = ctx["desglose_diario"]
        conc = ctx["conciliacion_descuentos"]

        self.assertEqual(
            sum((f["total"] for f in pagos), Decimal("0.00")), total,
            "La suma del desglose por método de pago no cuadra con total_periodo_clp",
        )
        self.assertEqual(
            sum((f["total"] for f in canales), Decimal("0.00")), total,
            "La suma del desglose por canal no cuadra con total_periodo_clp",
        )
        self.assertEqual(
            sum((f["total"] for f in diario), Decimal("0.00")), total,
            "La suma del desglose diario no cuadra con total_periodo_clp",
        )
        self.assertEqual(ctx["total_ordenes_completadas"], sum(f["cantidad"] for f in canales))
        self.assertEqual(ctx["total_ordenes_completadas"], sum(f["cantidad"] for f in diario))
        self.assertEqual(conc["total_neto"], total)
        self.assertEqual(
            conc["venta_bruta"] - conc["descuento_manual"] - conc["descuento_promocion"],
            conc["total_neto"],
        )
        self.assertEqual(conc["total_descuentos"], conc["descuento_manual"] + conc["descuento_promocion"])


class ReconciliacionDecimalDesgloseTests(DesgloseBaseTestCase):
    """Escenario multipaís/multidía con todos los métodos, canales y descuentos."""

    def setUp(self):
        super().setUp()
        self.categoria = self._categoria()
        self.plato = Plato.objects.create(
            restaurante=self.tenant,
            nombre="Lomo a lo Pobre",
            valor=Decimal("12990.00"),
            categoria=self.categoria,
        )
        self.menu = Menu.objects.create(
            restaurante=self.tenant,
            nombre="Combo Familiar",
            precio_menus=Decimal("19990.00"),
        )
        self.menu.platos.add(self.plato)
        self._crear_escenario()

    def _categoria(self):
        from Menu.models import Categoria

        return Categoria.objects.create(restaurante=self.tenant, nombre="Fondos")

    def _crear_escenario(self):
        # Día -2: legacy con y sin especificar + descuento manual.
        self.crear_orden("Efectivo", "12990.00", fecha=self.antier)
        self.crear_orden(None, "4500.50", fecha=self.antier, canal_venta=Orden.CANAL_WHATSAPP)
        self.crear_orden("", "3000.00", fecha=self.antier, descuento="500.00")

        # Día -1: transferencia, delivery, uber, pedidosya + promo + combo.
        self.crear_orden("Transferencia", "19990.00", fecha=self.ayer,
                         canal_venta=Orden.CANAL_DELIVERY)
        self.crear_orden("Delivery", "8900.00", fecha=self.ayer,
                         canal_venta=Orden.CANAL_UBER_EATS, descuento_promocion="900.00")
        self.crear_orden("Tarj. Débito", "7200.75", fecha=self.ayer,
                         canal_venta=Orden.CANAL_PEDIDOS_YA)
        self.crear_orden("Efectivo", "5400.00", fecha=self.ayer, descuento="400.00",
                         descuento_promocion="100.00")

        # Hoy: pedido con menú/combo (ítems menú) + crédito.
        combo = self.crear_orden("Tarj. Crédito", "19990.00", descuento="1000.00")
        OrdenItem.objects.create(
            restaurante=self.tenant, orden=combo, menu=self.menu,
            cantidad=1, precio_unitario=Decimal("19990.00"),
        )
        hoy_plato = self.crear_orden("Efectivo", "12990.00")
        OrdenItem.objects.create(
            restaurante=self.tenant, orden=hoy_plato, plato=self.plato,
            cantidad=1, precio_unitario=Decimal("12990.00"),
        )

        # Ruido que NO debe sumarse (estados, fechas y tenant ajenos).
        self.crear_orden("Efectivo", "99999.00", estado=Orden.ESTADO_EN_CURSO)
        self.crear_orden("Efectivo", "88888.00", estado=Orden.ESTADO_ELIMINADA)
        self.crear_orden("Efectivo", "77777.00", fecha=self.fuera_rango)
        self.crear_orden("Efectivo", "66666.00", tenant=self.otro, fecha=self.hoy)

    def _get_contexto(self):
        resp = self.client.get(self.url_rango(self.antier, self.hoy))
        self.assertEqual(resp.status_code, 200, resp.content[:500])
        return resp, resp.context

    def test_suma_exacta_de_los_cuatro_desgloses(self):
        _resp, ctx = self._get_contexto()
        self.assertReconciliacionExacta(ctx)
        # 9 órdenes completadas del tenant (antier 3 + ayer 4 + hoy 2);
        # jamás incluye el ruido de estados, fechas o tenant ajenos.
        self.assertEqual(ctx["total_ordenes_completadas"], 9)

        esperado = sum(
            (Decimal(m) for m in (
                "12990.00", "4500.50", "3000.00", "19990.00", "8900.00",
                "7200.75", "5400.00", "19990.00", "12990.00",
            )),
            Decimal("0.00"),
        )
        self.assertEqual(ctx["total_periodo_clp"], esperado)

    def test_desglose_pagos_merge_sin_especificar_y_total_exacto(self):
        _resp, ctx = self._get_contexto()
        filas = ctx["desglose_pagos"]
        etiquetas = [f["label"] for f in filas]
        # "Sin especificar" agrupa None y "" y queda al final.
        self.assertEqual(etiquetas[-1], "Sin especificar")
        self.assertEqual(etiquetas.count("Sin especificar"), 1)

        por_codigo = {f["codigo"]: f for f in filas}
        self.assertEqual(por_codigo["Sin especificar"]["cantidad"], 2)
        self.assertEqual(por_codigo["Sin especificar"]["total"], Decimal("7500.50"))
        self.assertEqual(por_codigo["Efectivo"]["cantidad"], 3)
        self.assertEqual(por_codigo["Tarj. Débito"]["total"], Decimal("7200.75"))
        self.assertEqual(por_codigo["Tarj. Crédito"]["total"], Decimal("19990.00"))
        self.assertEqual(por_codigo["Transferencia"]["total"], Decimal("19990.00"))
        self.assertEqual(por_codigo["Delivery"]["total"], Decimal("8900.00"))
        self.assertEqual(len(filas), 6)
        # Orden canónico según Orden.PAGO_CHOICES.
        canon = [code for code, _label in Orden.PAGO_CHOICES]
        idx = [canon.index(f["codigo"]) for f in filas[:-1]]
        self.assertEqual(idx, sorted(idx))

    def test_desglose_canales_agrupa_y_respeta_orden_canonico(self):
        _resp, ctx = self._get_contexto()
        filas = ctx["desglose_canales"]
        por_codigo = {f["codigo"]: f for f in filas}
        self.assertEqual(set(por_codigo), {"Local", "Whatsapp", "Delivery", "UberEats", "PedidosYa"})
        self.assertEqual(por_codigo["Local"]["cantidad"], 5)
        self.assertEqual(por_codigo["UberEats"]["total"], Decimal("8900.00"))
        self.assertEqual(por_codigo["Delivery"]["total"], Decimal("19990.00"))
        self.assertEqual(por_codigo["PedidosYa"]["total"], Decimal("7200.75"))
        canon = [code for code, _label in Orden.CANAL_CHOICES]
        idx = [canon.index(f["codigo"]) for f in filas]
        self.assertEqual(idx, sorted(idx))

    def test_desglose_diario_mas_reciente_primero_y_neto(self):
        _resp, ctx = self._get_contexto()
        filas = ctx["desglose_diario"]
        self.assertEqual([f["fecha_iso"] for f in filas],
                         [self.hoy.isoformat(), self.ayer.isoformat(), self.antier.isoformat()])
        for fila in filas:
            self.assertEqual(
                fila["venta_bruta"] - fila["descuentos"], fila["total"],
                "Cada día debe cuadrar: bruta - descuentos == neto",
            )

    def test_conciliacion_descuentos_matches_neto(self):
        _resp, ctx = self._get_contexto()
        conc = ctx["conciliacion_descuentos"]
        self.assertEqual(conc["descuento_manual"], Decimal("1900.00"))  # 500 + 400 + 1000
        self.assertEqual(conc["descuento_promocion"], Decimal("1000.00"))  # 900 + 100
        self.assertEqual(conc["ordenes_con_descuento_manual"], 3)
        self.assertEqual(conc["ordenes_con_descuento_promocion"], 2)
        self.assertEqual(conc["venta_bruta"], conc["total_neto"] + Decimal("2900.00"))

    def test_total_facturado_context_key_sigue_coincidiendo_float(self):
        _resp, ctx = self._get_contexto()
        self.assertEqual(ctx["total_facturado"], float(ctx["total_periodo_clp"]))


class ConciliacionDescuentosEspecificosTests(DesgloseBaseTestCase):
    def test_venta_bruta_no_se_infla_por_descuento_negativo(self):
        # Descuentos negativos legacy -> clamp a 0.00, sin inflar venta_bruta.
        self.crear_orden("Efectivo", "5000.00", descuento="-2000.00",
                         descuento_promocion="-500.00")
        resp = self.client.get(self.url())
        ctx = resp.context
        self.assertEqual(ctx["total_periodo_clp"], Decimal("5000.00"))
        conc = ctx["conciliacion_descuentos"]
        self.assertEqual(conc["descuento_manual"], Decimal("0.00"))
        self.assertEqual(conc["descuento_promocion"], Decimal("0.00"))
        self.assertEqual(conc["venta_bruta"], Decimal("5000.00"))
        self.assertReconciliacionExacta(ctx)

    def test_descuento_manual_y_promo_se_clamp_independiente(self):
        self.crear_orden("Efectivo", "3000.00", descuento="-100.00",
                         descuento_promocion="300.00")
        ctx = self.client.get(self.url()).context
        conc = ctx["conciliacion_descuentos"]
        self.assertEqual(conc["descuento_manual"], Decimal("0.00"))
        self.assertEqual(conc["descuento_promocion"], Decimal("300.00"))
        self.assertEqual(conc["venta_bruta"], Decimal("3300.00"))
        self.assertEqual(conc["total_neto"], Decimal("3000.00"))


class HbridoPagosYPagoTests(DesgloseBaseTestCase):
    """Concilia Orden.tipo_pago legacy y filas Pago (incluyendo pagos divididos)."""

    def test_orden_con_pago_dividido_se_atribuye_a_sus_metodos(self):
        # Orden POS legacy sin filas Pago -> usa Orden.tipo_pago.
        self.crear_orden("Efectivo", "10000.00", fecha=self.hoy)
        # Orden API con 2 filas Pago y tipo_pago=None -> reparto real.
        api = self.crear_orden(None, "10000.00", fecha=self.hoy,
                               canal_venta=Orden.CANAL_WHATSAPP)
        self.crear_pago(api, "Efectivo", "6000.00", propina="500.00")
        self.crear_pago(api, "Tarj. Débito", "4000.00", propina="300.00")

        ctx = self.client.get(self.url()).context
        self.assertTrue(ctx["tiene_pagos_divididos"])
        self.assertEqual(ctx["total_propinas_clp"], Decimal("800.00"))
        self.assertReconciliacionExacta(ctx)

        por_codigo = {f["codigo"]: f for f in ctx["desglose_pagos"]}
        # La orden con Pago NO debe caer en "Sin especificar".
        self.assertNotIn("Sin especificar", por_codigo)
        self.assertEqual(por_codigo["Efectivo"]["total"], Decimal("16000.00"))  # 10k + 6k
        self.assertEqual(por_codigo["Tarj. Débito"]["total"], Decimal("4000.00"))
        self.assertEqual(por_codigo["Efectivo"]["cantidad"], 2)
        self.assertEqual(por_codigo["Tarj. Débito"]["cantidad"], 1)

    def test_reparto_proporcional_residuo_un_centavo(self):
        # Objetivo 100.00 con tres pagos NO-efectivo de 40.00 (suma pagos=120 >
        # objetivo): sin efectivo que absorber, cae al reparto proporcional con
        # ajuste determinista de 1 centavo.
        orden = self.crear_orden(None, "100.00", fecha=self.hoy,
                                 canal_venta=Orden.CANAL_WHATSAPP)
        self.crear_pago(orden, "Tarj. Débito", "40.00")
        self.crear_pago(orden, "Transferencia", "40.00")
        self.crear_pago(orden, "Tarj. Crédito", "40.00")

        ctx = self.client.get(self.url()).context
        self.assertTrue(ctx["tiene_pagos_divididos"])
        self.assertReconciliacionExacta(ctx)
        self.assertEqual(ctx["total_periodo_clp"], Decimal("100.00"))
        self.assertEqual(
            sum((f["total"] for f in ctx["desglose_pagos"]), Decimal("0.00")),
            Decimal("100.00"),
        )

    def test_excedente_en_efectivo_se_absorbe_como_vuelto(self):
        # Orden de $5.000 pagada $2.000 con Tarj. Débito + $5.000 en Efectivo
        # ($2.000 de vuelto): el excedente se absorbe íntegramente en Efectivo,
        # sin distorsionar el cargo no-efectivo.
        orden = self.crear_orden(None, "5000.00", fecha=self.hoy)
        self.crear_pago(orden, "Tarj. Débito", "2000.00")
        self.crear_pago(orden, "Efectivo", "5000.00")

        ctx = self.client.get(self.url()).context
        self.assertTrue(ctx["tiene_pagos_divididos"])
        self.assertReconciliacionExacta(ctx)
        self.assertEqual(ctx["total_periodo_clp"], Decimal("5000.00"))

        por_codigo = {f["codigo"]: f for f in ctx["desglose_pagos"]}
        self.assertEqual(por_codigo["Tarj. Débito"]["total"], Decimal("2000.00"))
        self.assertEqual(por_codigo["Efectivo"]["total"], Decimal("3000.00"))
        self.assertEqual(
            sum((f["total"] for f in ctx["desglose_pagos"]), Decimal("0.00")),
            Decimal("5000.00"),
        )

    def test_orden_monto_cero_con_pago_no_divide_por_cero(self):
        orden = self.crear_orden(None, "0.00", fecha=self.hoy)
        self.crear_pago(orden, "Efectivo", "0.00", propina="200.00")

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        self.assertEqual(ctx["total_periodo_clp"], Decimal("0.00"))
        self.assertReconciliacionExacta(ctx)
        # La propina registrada se refleja aunque el neto sea cero.
        self.assertEqual(ctx["total_propinas_clp"], Decimal("200.00"))

    def test_pago_con_monto_que_excede_objetivo_ajusta_a_total_orden(self):
        orden = self.crear_orden(None, "5000.00", fecha=self.hoy)
        self.crear_pago(orden, "Efectivo", "3000.00")
        self.crear_pago(orden, "Transferencia", "4000.00")  # suma 7000 > 5000

        ctx = self.client.get(self.url()).context
        self.assertReconciliacionExacta(ctx)
        self.assertEqual(ctx["total_periodo_clp"], Decimal("5000.00"))

    def test_sin_pagos_divididos_falso(self):
        self.crear_orden("Efectivo", "1500.00", fecha=self.hoy)
        ctx = self.client.get(self.url()).context
        self.assertFalse(ctx["tiene_pagos_divididos"])


class AislamientoEstadosFechasYTenantTests(DesgloseBaseTestCase):
    def test_excluye_no_completadas_fuera_rango_y_otro_tenant(self):
        self.crear_orden("Efectivo", "1000.00", fecha=self.hoy)
        self.crear_orden("Efectivo", "2000.00", estado=Orden.ESTADO_EN_CURSO, fecha=self.hoy)
        self.crear_orden("Efectivo", "3000.00", estado=Orden.ESTADO_ELIMINADA, fecha=self.hoy)
        self.crear_orden("Efectivo", "4000.00", fecha=self.fuera_rango)
        self.crear_orden("Efectivo", "5000.00", tenant=self.otro, fecha=self.hoy)
        # Pago de otro tenant no debe filtrarse en el desglose del tenant activo.
        orden_ajena = self.crear_orden("Efectivo", "6000.00", tenant=self.otro, fecha=self.hoy)
        self.crear_pago(orden_ajena, "Efectivo", "6000.00")

        ctx = self.client.get(self.url_rango(self.hoy, self.hoy)).context
        self.assertEqual(ctx["total_periodo_clp"], Decimal("1000.00"))
        self.assertEqual(ctx["total_ordenes_completadas"], 1)
        self.assertReconciliacionExacta(ctx)

    def test_ruta_canonica_y_legacy_aislan_al_tenant_activo(self):
        self.crear_orden("Efectivo", "1234.00", fecha=self.hoy)
        otro = self.crear_orden("Tarj. Débito", "99999.00", tenant=self.otro, fecha=self.hoy)
        self.crear_pago(otro, "Tarj. Débito", "99999.00")

        # Ruta canónica /r/<slug>/analisis/.
        ctx_canon = self.client.get(self.url(self.tenant)).context
        self.assertEqual(ctx_canon["total_periodo_clp"], Decimal("1234.00"))

        # Ruta legacy /data_analisis/ (usa el tenant de la sesión activa).
        resp_legacy = self.client.get("/data_analisis/")
        self.assertEqual(resp_legacy.status_code, 200)
        self.assertEqual(resp_legacy.context["total_periodo_clp"], Decimal("1234.00"))
        self.assertReconciliacionExacta(resp_legacy.context)


class PeriodoVacioYFallbackTests(DesgloseBaseTestCase):
    def test_periodo_vacio_devuelve_cero_y_estado_vacio(self):
        # Una orden en una fecha fuera del rango solicitado -> período vacío.
        self.crear_orden("Efectivo", "9999.00", fecha=self.fuera_rango)

        resp = self.client.get(self.url_rango(self.hoy, self.hoy))
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        self.assertEqual(ctx["total_periodo_clp"], Decimal("0.00"))
        self.assertEqual(ctx["desglose_pagos"], [])
        self.assertEqual(ctx["desglose_canales"], [])
        self.assertEqual(ctx["desglose_diario"], [])
        self.assertContains(resp, "No hay ventas completadas en este período.")
        self.assertContains(resp, "$0")

    def test_fecha_invalida_usa_fallback_desglose_vacio(self):
        self.crear_orden("Efectivo", "5000.00", fecha=self.hoy)
        resp = self.client.get(
            self.url() + "?fecha_inicio=no-es-fecha&fecha_fin=no-es-fecha"
        )
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        self.assertEqual(ctx["total_periodo_clp"], Decimal("0.00"))
        self.assertEqual(ctx["desglose_pagos"], [])
        self.assertFalse(ctx["tiene_pagos_divididos"])

    def test_rango_invertido_no_produce_error(self):
        self.crear_orden("Efectivo", "1500.00", fecha=self.hoy)
        resp = self.client.get(self.url_rango(self.hoy, self.ayer))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("total_periodo_clp", resp.context)


class RbacDesgloseTests(DesgloseBaseTestCase):
    def _logout_limpiar(self):
        self.client.logout()
        session = self.client.session
        for key in ("restaurante_id", "active_tenant_slug", "cajero_id"):
            session.pop(key, None)
        session.save()

    def test_anonimo_redirige_a_login_admin_en_ambas_rutas(self):
        self._logout_limpiar()
        for url in (self.url(self.tenant), "/data_analisis/"):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/login_admin/", resp["Location"])

    def test_sesion_caja_nivel1_no_staff_redirige_a_login_admin(self):
        cajero_user = User.objects.create_user(
            username="cajero_analisis",
            password="password123",
            is_staff=False,
        )
        cajero = Cajero.objects.create(
            restaurante=self.tenant,
            user=cajero_user,
            nombre="Cajero Caja",
            codigo_empleado="CAJ-AN-1",
            pin_hash="hash-pin-x",
        )
        self.client.logout()
        self.client.login(username="cajero_analisis", password="password123")
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["active_tenant_slug"] = self.tenant.slug
        session["cajero_id"] = cajero.id
        session.save()

        for url in (self.url(self.tenant), "/data_analisis/"):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/login_admin/", resp["Location"])

    def test_admin_staff_accede_a_ambas_rutas(self):
        for url in (self.url(self.tenant), "/data_analisis/"):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)


class PlantillaJsonSeguridadJsTests(DesgloseBaseTestCase):
    def setUp(self):
        super().setUp()
        self.crear_orden("Efectivo", "10000.00", fecha=self.hoy, descuento="500.00",
                         canal_venta=Orden.CANAL_LOCAL)
        orden_split = self.crear_orden(None, "5000.00", fecha=self.ayer,
                                       canal_venta=Orden.CANAL_WHATSAPP)
        self.crear_pago(orden_split, "Efectivo", "3000.00", propina="250.00")
        self.crear_pago(orden_split, "Tarj. Débito", "2000.00", propina="100.00")

        self.resp = self.client.get(self.url_rango(self.ayer, self.hoy))
        self.assertEqual(self.resp.status_code, 200)

    def test_html_contiene_marcadores_de_la_seccion_desglose(self):
        html = self.resp.content.decode("utf-8")
        self.assertIn('id="desglose-periodo-clp"', html)
        self.assertIn('data-section="conciliacion-descuentos"', html)
        self.assertIn('data-table="desglose-pagos"', html)
        self.assertIn('data-table="desglose-canales"', html)
        self.assertIn('data-table="desglose-diario"', html)
        # Enlace "Ver día" con ?fecha=.
        self.assertIn("Ver día", html)
        self.assertIn("?fecha=", html)
        self.assertIn(f"?fecha={self.hoy.isoformat()}", html)

    def test_toggles_de_modo_de_grafico(self):
        html = self.resp.content.decode("utf-8")
        self.assertIn('data-chart-target="chartPagos" data-chart-mode="clp" aria-pressed="true"', html)
        self.assertIn('data-chart-target="chartPagos" data-chart-mode="cantidad"', html)
        self.assertIn('data-chart-target="chartCanales" data-chart-mode="clp" aria-pressed="true"', html)
        self.assertIn('data-chart-target="chartCanales" data-chart-mode="cantidad"', html)

    def test_nota_de_propinas_y_footnote_de_pagos_divididos(self):
        html = self.resp.content.decode("utf-8")
        # Propina total = 350.00 > 0 -> nota visible.
        self.assertContains(self.resp, "Propinas registradas en pagos")
        self.assertIn("350", html)
        # Pagos divididos presentes -> footnote.
        self.assertIn("Hay pagos divididos en el período", html)

    def test_json_de_graficos_coincide_con_totales_clp(self):
        ctx = self.resp.context
        pagos_labels = json.loads(ctx["tipos_pago_labels"])
        pagos_counts = json.loads(ctx["tipos_pago_data"])
        pagos_totales = json.loads(ctx["pagos_totales_json"])
        self.assertEqual(len(pagos_labels), len(pagos_totales))
        self.assertEqual(len(pagos_counts), len(pagos_totales))
        # La orden con filas Pago se atribuye a sus métodos reales, no a "Sin especificar".
        self.assertNotIn("Sin especificar", pagos_labels)

        canales_labels = json.loads(ctx["canales_venta_labels"])
        canales_totales = json.loads(ctx["canales_totales_json"])
        self.assertEqual(len(canales_labels), len(canales_totales))

        # Totales CLP exactos: 15.000 en total (10.000 + 5.000).
        self.assertEqual(
            round(sum(pagos_totales, 0.0), 2), float(ctx["total_periodo_clp"])
        )
        self.assertEqual(
            round(sum(canales_totales, 0.0), 2), float(ctx["total_periodo_clp"])
        )

        # Efectivo = 10.000 (orden legacy) + 3.000 (pago split) = 13.000.
        idx_efectivo = pagos_labels.index("Efectivo")
        self.assertEqual(pagos_totales[idx_efectivo], 13000.0)
        idx_debito = pagos_labels.index("Tarjeta de Débito")
        self.assertEqual(pagos_totales[idx_debito], 2000.0)

    def test_html_js_con_etiquetas_script_balanceadas_sin_operadores_modernos(self):
        with open("Menu/templates/Menu/data_analisis.html", encoding="utf-8") as fh:
            template = fh.read()
        self.assertEqual(template.count("<script"), template.count("</script>"),
                         "Las etiquetas <script>/</script> deben estar balanceadas")
        self.assertNotIn("?.", template, "Operador optional chaining prohibido (Opera viejo)")
        self.assertNotIn("??", template, "Operador nullish coalescing prohibido (Opera viejo)")


class AnalisisJsonScriptXssTests(DesgloseBaseTestCase):
    """El JSON de gráficos se incrusta en <script> y debe escapar caracteres peligrosos."""

    PAYLOAD = "</script><script>alert(1)</script>"

    def setUp(self):
        super().setUp()
        orden = self.crear_orden(None, "5000.00", fecha=self.hoy)
        self.crear_pago(orden, self.PAYLOAD, "5000.00")
        self.resp = self.client.get(self.url())
        self.assertEqual(self.resp.status_code, 200)

    def test_json_de_graficos_escapa_cierre_de_script(self):
        html = self.resp.content.decode("utf-8")
        self.assertNotIn("</script><script>", html,
                         "El payload no debe cerrar la etiqueta <script> en crudo")
        self.assertIn("\\u003c/script\\u003e", html,
                      "El JSON debe escapar '<' como \\u003c (estilo json_script)")
        # El JSON sigue siendo válido y conserva el valor original tras parsear.
        labels = json.loads(self.resp.context["tipos_pago_labels"])
        self.assertIn(self.PAYLOAD, labels)

    def test_tabla_html_sigue_escapando_el_texto(self):
        html = self.resp.content.decode("utf-8")
        self.assertIn("&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;", html)
