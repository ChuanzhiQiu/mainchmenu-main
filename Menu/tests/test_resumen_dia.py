"""
Pruebas del "Resumen del Día" (cierre de caja).

Cubre estrictamente lo pedido por el usuario:
1. Sin sesión de restaurante -> redirect a login_restaurante (sin fuga de datos).
2. Un cajero NO staff accede (200) y ve el enlace en la navbar.
3. Solo agrega órdenes Completadas del día seleccionado del tenant activo,
   agrupadas por tipo de pago (incluye merge de None/"" en "Sin especificar").
4. Excluye En curso/Eliminada, otros días, otros tenants.
5. `?fecha=YYYY-MM-DD` permite consultar días anteriores; fechas inválidas o
   futuras caen limpiamente en HOY (nunca 500).
6. La suma Decimal del desglose coincide exactamente con total_dia.
7. Día vacío -> $0 y mensaje de estado vacío.
8. CSS compilado presente y sin clases prohibidas en la plantilla.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from Menu.models import Orden, Pago, Restaurante
from Menu.services.analisis_service import (
    construir_resumen_dia_pagos,
    imputar_pagos_orden,
)


class ResumenDiaBaseTestCase(TestCase):
    def setUp(self):
        self.tenant = Restaurante.objects.create(
            nombre="Resumen Tenant A", slug="resumen-tenant-a"
        )
        self.otro = Restaurante.objects.create(
            nombre="Resumen Tenant B", slug="resumen-tenant-b"
        )
        self.hoy = timezone.localdate()
        self.ayer = self.hoy - timedelta(days=1)
        self.manana = self.hoy + timedelta(days=1)

        # Cajero de caja: sesión de restaurante, NO staff.
        self.cajero_user = User.objects.create_user(
            username="cajero_resumen", password="password123", is_staff=False
        )
        self.client.login(username="cajero_resumen", password="password123")
        self.activar_sesion(self.tenant)

    # ------------------------------------------------------------------ helpers
    def activar_sesion(self, tenant):
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        for key in ("cajero_id", "turno_id", "cajero_bloqueado"):
            session.pop(key, None)
        session.save()

    def crear_orden(self, tipo_pago, monto, estado=Orden.ESTADO_COMPLETADA,
                    tenant=None, fecha=None, cliente="Cliente Resumen",
                    canal_venta=Orden.CANAL_LOCAL, descuento="0.00",
                    descuento_promocion="0.00", hora=None,
                    fecha_completada=None):
        orden = Orden.objects.create(
            restaurante=tenant or self.tenant,
            cliente=cliente,
            tipo_pago=tipo_pago,
            estado=estado,
            monto_total=Decimal(monto),
            canal_venta=canal_venta,
            descuento=Decimal(descuento),
            descuento_promocion=Decimal(descuento_promocion),
        )
        # `fecha`/`hora`/`fecha_completada` se sobrescriben vía UPDATE para simular
        # días previos, horas concretas o timestamps de completado controlados.
        updates = {}
        if fecha is not None:
            updates["fecha"] = fecha
        if hora is not None:
            updates["hora"] = hora
        if fecha_completada is not None:
            updates["fecha_completada"] = fecha_completada
        if updates:
            Orden.objects.filter(pk=orden.pk).update(**updates)
            orden.refresh_from_db()
        return orden

    def url(self, tenant=None):
        return f"/r/{(tenant or self.tenant).slug}/resumen-dia/"


class AccesoResumenDiaTests(ResumenDiaBaseTestCase):
    def test_sin_sesion_redirige_a_login_restaurante(self):
        self.client.logout()
        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login_restaurante/", resp["Location"])

    def test_cajero_no_staff_accede_y_ve_enlace_en_navbar(self):
        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertContains(resp, "Resumen del Día")
        self.assertContains(resp, self.url())

    def test_enlace_navbar_visible_para_caja_sin_staff(self):
        resp = self.client.get(self.url())
        self.assertFalse(self.cajero_user.is_staff)
        self.assertContains(resp, 'href="/r/resumen-tenant-a/resumen-dia/"')


class AgregacionResumenDiaTests(ResumenDiaBaseTestCase):
    def test_agrupa_por_tipo_de_pago_solo_hoy_y_completadas(self):
        self.crear_orden("Efectivo", "5000.00")
        self.crear_orden("Efectivo", "2500.50")
        self.crear_orden("Tarj. Débito", "10000.00")
        self.crear_orden("Tarj. Crédito", "7000.00")
        self.crear_orden("Transferencia", "3000.00")
        self.crear_orden("Delivery", "8900.00")

        # Ruido que NO debe sumarse:
        self.crear_orden("Efectivo", "99999.00", estado=Orden.ESTADO_EN_CURSO)
        self.crear_orden("Efectivo", "88888.00", estado=Orden.ESTADO_ELIMINADA)
        self.crear_orden("Efectivo", "77777.00", fecha=self.ayer)
        self.crear_orden("Tarj. Crédito", "66666.00", tenant=self.otro)

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)

        desglose = {f["tipo_pago"]: f for f in resp.context["desglose_pagos"]}
        self.assertEqual(
            set(desglose),
            {"Efectivo", "Tarj. Débito", "Tarj. Crédito", "Transferencia", "Delivery"},
        )
        self.assertEqual(desglose["Efectivo"]["cantidad"], 2)
        self.assertEqual(desglose["Efectivo"]["total"], Decimal("7500.50"))
        self.assertEqual(desglose["Delivery"]["total"], Decimal("8900.00"))

        self.assertEqual(resp.context["cantidad_total"], 6)
        self.assertEqual(resp.context["total_dia"], Decimal("36400.50"))

    def test_merge_none_y_vacio_en_sin_especificar(self):
        self.crear_orden(None, "1000.00")
        self.crear_orden("", "2000.00")
        self.crear_orden("   ", "3000.00")

        resp = self.client.get(self.url())
        desglose = {f["tipo_pago"]: f for f in resp.context["desglose_pagos"]}
        self.assertIn("Sin especificar", desglose)
        self.assertEqual(desglose["Sin especificar"]["cantidad"], 3)
        self.assertEqual(desglose["Sin especificar"]["total"], Decimal("6000.00"))
        self.assertEqual(resp.context["total_dia"], Decimal("6000.00"))

    def test_get_sin_fecha_muestra_solo_hoy(self):
        self.crear_orden("Efectivo", "4000.00", fecha=self.ayer)
        self.crear_orden("Efectivo", "1500.00")

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["total_dia"], Decimal("1500.00"))
        self.assertEqual(resp.context["cantidad_total"], 1)
        self.assertEqual(resp.context["fecha_seleccionada"], self.hoy)
        self.assertEqual(resp.context["fecha_hoy"], self.hoy)
        self.assertTrue(resp.context["es_hoy"])
        self.assertIsNone(resp.context["fecha_siguiente"])
        self.assertEqual(resp.context["fecha_anterior"], self.ayer)

    def test_consulta_dia_anterior_aislado_y_con_navegacion(self):
        self.crear_orden("Efectivo", "4000.00", fecha=self.ayer)
        self.crear_orden("Tarj. Débito", "6000.00", fecha=self.ayer)

        # Ruido que NO debe sumarse al día anterior:
        self.crear_orden("Efectivo", "1500.00")  # hoy
        self.crear_orden("Efectivo", "99999.00", estado=Orden.ESTADO_EN_CURSO,
                         fecha=self.ayer)
        self.crear_orden("Efectivo", "88888.00", estado=Orden.ESTADO_ELIMINADA,
                         fecha=self.ayer)
        self.crear_orden("Efectivo", "77777.00", tenant=self.otro, fecha=self.ayer)

        resp = self.client.get(self.url() + f"?fecha={self.ayer.isoformat()}")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["fecha_seleccionada"], self.ayer)
        self.assertFalse(resp.context["es_hoy"])
        self.assertEqual(resp.context["fecha_siguiente"], self.hoy)
        self.assertEqual(resp.context["fecha_anterior"], self.ayer - timedelta(days=1))

        desglose = {f["tipo_pago"]: f for f in resp.context["desglose_pagos"]}
        self.assertEqual(set(desglose), {"Efectivo", "Tarj. Débito"})
        self.assertEqual(desglose["Efectivo"]["cantidad"], 1)
        self.assertEqual(desglose["Efectivo"]["total"], Decimal("4000.00"))
        self.assertEqual(resp.context["cantidad_total"], 2)
        self.assertEqual(resp.context["total_dia"], Decimal("10000.00"))

        # Navegación pura HTML: día anterior, siguiente y acceso rápido a Hoy.
        self.assertContains(resp, f"?fecha={(self.ayer - timedelta(days=1)).isoformat()}")
        self.assertContains(resp, f"?fecha={self.hoy.isoformat()}")
        self.assertContains(resp, self.url())
        self.assertContains(resp, "Hoy")
        self.assertContains(resp, self.ayer.strftime("%d/%m/%Y"))

    def test_fecha_invalida_cae_en_hoy(self):
        self.crear_orden("Efectivo", "2500.00")
        resp = self.client.get(self.url() + "?fecha=no-es-fecha")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["fecha_seleccionada"], self.hoy)
        self.assertTrue(resp.context["es_hoy"])
        self.assertEqual(resp.context["total_dia"], Decimal("2500.00"))

    def test_fecha_futura_se_recorta_a_hoy(self):
        self.crear_orden("Efectivo", "2500.00")
        resp = self.client.get(self.url() + f"?fecha={self.manana.isoformat()}")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["fecha_seleccionada"], self.hoy)
        self.assertTrue(resp.context["es_hoy"])
        self.assertIsNone(resp.context["fecha_siguiente"])
        self.assertEqual(resp.context["total_dia"], Decimal("2500.00"))

    def test_dia_anterior_sin_ventas_muestra_cero(self):
        self.crear_orden("Efectivo", "2500.00")
        resp = self.client.get(self.url() + f"?fecha={self.ayer.isoformat()}")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["total_dia"], Decimal("0.00"))
        self.assertEqual(resp.context["desglose_pagos"], [])
        self.assertContains(
            resp,
            f"No hay ventas completadas para el {self.ayer.strftime('%d/%m/%Y')}.",
        )

    def test_suma_decimal_del_desglose_igual_al_total_dia(self):
        for tipo, monto in [
            ("Efectivo", "1234.56"),
            ("Tarj. Débito", "0.10"),
            ("Tarj. Crédito", "0.20"),
            ("Transferencia", "99999.99"),
            ("Junaeb", "450.00"),
        ]:
            self.crear_orden(tipo, monto)

        resp = self.client.get(self.url())
        filas = resp.context["desglose_pagos"]
        suma = sum((f["total"] for f in filas), Decimal("0.00"))
        self.assertEqual(suma, resp.context["total_dia"])
        self.assertEqual(resp.context["total_dia"], Decimal("101684.85"))

        esperado = (
            Orden.objects.filter(
                restaurante=self.tenant,
                fecha=self.hoy,
                estado=Orden.ESTADO_COMPLETADA,
            ).aggregate(t=Sum("monto_total"))["t"]
        )
        self.assertEqual(resp.context["total_dia"], esperado)

    def test_dia_vacio_muestra_cero_y_estado_vacio(self):
        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["total_dia"], Decimal("0.00"))
        self.assertEqual(resp.context["cantidad_total"], 0)
        self.assertEqual(resp.context["desglose_pagos"], [])
        self.assertContains(resp, "$0")
        self.assertContains(
            resp,
            f"No hay ventas completadas para el {self.hoy.strftime('%d/%m/%Y')}",
        )


class DetalleDesplegableYPagosHibridosTests(ResumenDiaBaseTestCase):
    """Detalle desplegable por tipo de pago y conciliación híbrida Pago/Orden."""

    def _dt_local(self, hora, minuto=0):
        tz = timezone.get_current_timezone()
        return datetime.combine(self.hoy, time(hora, minuto), tzinfo=tz)

    def _desglose(self, resp):
        return {f["tipo_pago"]: f for f in resp.context["desglose_pagos"]}

    def test_detalle_ordenes_por_tipo_pago_orden_cronologico_y_campos(self):
        # Se crea primero la orden MÁS TARDE para demostrar que el orden es por
        # hora de completado y no por ID / orden de creación.
        efectivo_tarde = self.crear_orden(
            "Efectivo", "5000.00", cliente="Cliente Efectivo Tarde",
            fecha_completada=self._dt_local(15, 40),
        )
        efectivo_mediodia = self.crear_orden(
            "Efectivo", "3000.00", cliente="Cliente Efectivo Mediodia",
            fecha_completada=self._dt_local(12, 15),
        )
        transferencia = self.crear_orden(
            "Transferencia", "2000.00", cliente="Cliente Transfer",
            hora=time(13, 5),
        )
        delivery_uber = self.crear_orden(
            "Delivery", "7000.00", cliente="Ana Uber",
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        debito_desc = self.crear_orden(
            "Tarj. Débito", "8000.00", cliente="Pedro Desc",
            descuento="1500.00", descuento_promocion="500.00",
        )

        # Ruido que NO debe aparecer en ningún detalle ni en el HTML.
        noise_en_curso = self.crear_orden(
            "Efectivo", "99999.00", estado=Orden.ESTADO_EN_CURSO,
            cliente="Noise EnCurso",
        )
        noise_eliminada = self.crear_orden(
            "Efectivo", "88888.00", estado=Orden.ESTADO_ELIMINADA,
            cliente="Noise Eliminada",
        )
        noise_ayer = self.crear_orden(
            "Efectivo", "77777.00", fecha=self.ayer, cliente="Noise Ayer",
        )
        noise_otro = self.crear_orden(
            "Efectivo", "66666.00", tenant=self.otro, cliente="Noise OtroTenant",
        )
        noise = [noise_en_curso, noise_eliminada, noise_ayer, noise_otro]

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        # Contrato estructural de cada fila y coherencia cantidad/monto.
        for tipo, fila in desglose.items():
            with self.subTest(tipo_pago=tipo):
                self.assertIn("ordenes", fila)
                self.assertIsInstance(fila["ordenes"], list)
                self.assertEqual(len(fila["ordenes"]), fila["cantidad"])
                self.assertEqual(
                    sum((o["monto"] for o in fila["ordenes"]), Decimal("0.00")),
                    fila["total"],
                )
                for orden_dict in fila["ordenes"]:
                    self.assertEqual(
                        set(orden_dict),
                        {
                            "id", "hora", "cliente", "canal", "monto",
                            "monto_orden_total", "descuento_total",
                            "tiene_descuento", "es_pago_dividido",
                        },
                    )
                    self.assertIsInstance(orden_dict["monto"], Decimal)
                    self.assertIsInstance(orden_dict["monto_orden_total"], Decimal)
                    self.assertIsInstance(orden_dict["descuento_total"], Decimal)
                    self.assertIsInstance(orden_dict["tiene_descuento"], bool)
                    self.assertIsInstance(orden_dict["es_pago_dividido"], bool)
                    self.assertRegex(orden_dict["hora"], r"^\d{2}:\d{2}$")

        # Efectivo: orden ascendente por hora de completado (12:15 antes de 15:40).
        efectivo = desglose["Efectivo"]
        self.assertEqual(
            [o["id"] for o in efectivo["ordenes"]],
            [efectivo_mediodia.id, efectivo_tarde.id],
        )
        self.assertEqual(efectivo["ordenes"][0]["hora"], "12:15")
        self.assertEqual(efectivo["ordenes"][1]["hora"], "15:40")
        self.assertIsNone(efectivo["ordenes"][0]["canal"])
        self.assertFalse(efectivo["ordenes"][0]["tiene_descuento"])
        self.assertFalse(efectivo["ordenes"][0]["es_pago_dividido"])

        # Transferencia sin fecha_completada: fallback a `hora`.
        transfer = desglose["Transferencia"]
        self.assertEqual([o["id"] for o in transfer["ordenes"]], [transferencia.id])
        self.assertEqual(transfer["ordenes"][0]["hora"], "13:05")

        # Delivery por Uber Eats expone el label del canal.
        delivery = desglose["Delivery"]
        self.assertEqual(delivery["ordenes"][0]["id"], delivery_uber.id)
        self.assertEqual(delivery["ordenes"][0]["canal"], "Uber Eats")
        self.assertEqual(delivery["ordenes"][0]["cliente"], "Ana Uber")

        # Descuentos: descuento + descuento_promocion.
        debito = desglose["Tarj. Débito"]
        self.assertEqual(debito["ordenes"][0]["id"], debito_desc.id)
        self.assertEqual(debito["ordenes"][0]["monto_orden_total"], Decimal("8000.00"))
        self.assertEqual(debito["ordenes"][0]["descuento_total"], Decimal("2000.00"))
        self.assertTrue(debito["ordenes"][0]["tiene_descuento"])

        # Aislamiento: nada de ruido en el detalle.
        ids_detalle = {
            o["id"] for fila in desglose.values() for o in fila["ordenes"]
        }
        for ruido in noise:
            self.assertNotIn(ruido.id, ids_detalle)

        html = resp.content.decode("utf-8")
        for ruido in noise:
            self.assertNotIn(ruido.cliente, html)
            self.assertNotIn(f"#{ruido.id}", html)

        # HTML del detalle desplegable.
        self.assertIn("<details", html)
        self.assertIn("<summary", html)
        self.assertIn("dish-desc", html)
        self.assertIn("dish-chevron", html)
        self.assertIn(f"#{efectivo_mediodia.id}", html)
        self.assertIn(f"#{efectivo_tarde.id}", html)
        self.assertIn("12:15", html)
        self.assertIn("15:40", html)
        self.assertIn("13:05", html)
        self.assertIn("Ana Uber", html)
        self.assertIn("Uber Eats", html)
        self.assertIn("Desc. -$2.000", html)
        self.assertNotIn("Local / Salón", html)

    def test_pagos_divididos_hibridos_cuadran_total_y_cuentan_orden_una_vez(self):
        orden_a = self.crear_orden(
            "Efectivo", "15000.00", cliente="Split Cliente",
        )
        Pago.objects.create(
            restaurante=self.tenant, orden=orden_a, metodo_pago="Efectivo",
            monto=Decimal("10000.00"),
        )
        Pago.objects.create(
            restaurante=self.tenant, orden=orden_a, metodo_pago="Tarj. Débito",
            monto=Decimal("5000.00"), propina=Decimal("1000.00"),
        )
        orden_b = self.crear_orden(
            "Tarj. Débito", "8000.00", cliente="Legacy Cliente",
        )

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        efectivo = desglose["Efectivo"]
        self.assertEqual(efectivo["cantidad"], 1)
        self.assertEqual(efectivo["total"], Decimal("10000.00"))
        self.assertEqual(len(efectivo["ordenes"]), 1)
        self.assertEqual(efectivo["ordenes"][0]["id"], orden_a.id)
        self.assertEqual(efectivo["ordenes"][0]["monto"], Decimal("10000.00"))
        self.assertTrue(efectivo["ordenes"][0]["es_pago_dividido"])
        self.assertEqual(
            efectivo["ordenes"][0]["monto_orden_total"], Decimal("15000.00")
        )

        debito = desglose["Tarj. Débito"]
        self.assertEqual(debito["cantidad"], 2)
        self.assertEqual(debito["total"], Decimal("13000.00"))
        por_id = {o["id"]: o for o in debito["ordenes"]}
        self.assertEqual(set(por_id), {orden_a.id, orden_b.id})
        self.assertEqual(por_id[orden_a.id]["monto"], Decimal("5000.00"))
        self.assertTrue(por_id[orden_a.id]["es_pago_dividido"])
        self.assertEqual(por_id[orden_b.id]["monto"], Decimal("8000.00"))
        self.assertFalse(por_id[orden_b.id]["es_pago_dividido"])

        # La propina NO suma al total del día y la orden dividida cuenta UNA sola vez.
        self.assertEqual(resp.context["total_dia"], Decimal("23000.00"))
        self.assertEqual(resp.context["cantidad_total"], 2)
        self.assertTrue(resp.context["tiene_pagos_divididos"])
        self.assertContains(resp, "Parcial (orden $15.000)")

    def test_vuelto_efectivo_y_absorcion_total_no_crea_fila_fantasma(self):
        orden_1 = self.crear_orden("Efectivo", "12500.00", cliente="Vuelto")
        Pago.objects.create(
            restaurante=self.tenant, orden=orden_1, metodo_pago="Efectivo",
            monto=Decimal("20000.00"),
        )
        orden_2 = self.crear_orden("Efectivo", "10000.00", cliente="Absorbido")
        Pago.objects.create(
            restaurante=self.tenant, orden=orden_2, metodo_pago="Tarj. Débito",
            monto=Decimal("10000.00"),
        )
        Pago.objects.create(
            restaurante=self.tenant, orden=orden_2, metodo_pago="Efectivo",
            monto=Decimal("5000.00"),
        )

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        efectivo = desglose["Efectivo"]
        self.assertEqual(efectivo["cantidad"], 1)
        self.assertEqual(efectivo["total"], Decimal("12500.00"))
        self.assertEqual([o["id"] for o in efectivo["ordenes"]], [orden_1.id])
        self.assertEqual(efectivo["ordenes"][0]["monto"], Decimal("12500.00"))
        self.assertFalse(efectivo["ordenes"][0]["es_pago_dividido"])

        debito = desglose["Tarj. Débito"]
        self.assertEqual(debito["cantidad"], 1)
        self.assertEqual(debito["total"], Decimal("10000.00"))
        self.assertEqual([o["id"] for o in debito["ordenes"]], [orden_2.id])
        self.assertEqual(debito["ordenes"][0]["monto"], Decimal("10000.00"))
        self.assertFalse(debito["ordenes"][0]["es_pago_dividido"])

        self.assertEqual(resp.context["total_dia"], Decimal("22500.00"))
        self.assertEqual(resp.context["cantidad_total"], 2)

    def test_aislamiento_pagos_cross_tenant(self):
        self.crear_orden("Efectivo", "5000.00", cliente="Propio Cliente")
        orden_otro = self.crear_orden(
            "Transferencia", "9000.00", tenant=self.otro, cliente="Otro Cliente",
        )
        Pago.objects.create(
            restaurante=self.otro, orden=orden_otro, metodo_pago="Tarj. Crédito",
            monto=Decimal("9000.00"),
        )

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        self.assertEqual(set(desglose), {"Efectivo"})
        self.assertEqual(desglose["Efectivo"]["total"], Decimal("5000.00"))
        self.assertEqual(resp.context["cantidad_total"], 1)
        self.assertEqual(resp.context["total_dia"], Decimal("5000.00"))
        self.assertNotContains(resp, "Otro Cliente")
        self.assertNotContains(resp, "Tarj. Crédito")

    def test_orden_monto_cero_con_descuento_total_aparece_en_detalle(self):
        self.crear_orden(
            "Efectivo", "0.00", descuento="5000.00", cliente="Cortesia",
        )

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        efectivo = desglose["Efectivo"]
        self.assertEqual(efectivo["cantidad"], 1)
        self.assertEqual(efectivo["total"], Decimal("0.00"))
        self.assertEqual(len(efectivo["ordenes"]), 1)
        self.assertEqual(efectivo["ordenes"][0]["monto"], Decimal("0.00"))
        self.assertTrue(efectivo["ordenes"][0]["tiene_descuento"])
        self.assertEqual(resp.context["cantidad_total"], 1)


class CasosBordeResumenDiaTests(ResumenDiaBaseTestCase):
    """Casos borde de robustez: redondeo extremo, duplicados, escape y queries."""

    def _desglose(self, resp):
        return {f["tipo_pago"]: f for f in resp.context["desglose_pagos"]}

    def test_imputar_pagos_orden_redondeo_extremo_y_cero_multi_pago(self):
        # Reparto con tantos métodos que el prorrateo redondea al alza cada uno:
        # el ajuste a la baja debe dejar la suma exacta y ningún monto <= 0.
        asignado, _dividido = imputar_pagos_orden(
            Decimal("0.02"),
            "Efectivo",
            [
                {"metodo_pago": metodo, "monto": Decimal("10.00")}
                for metodo in ("Efectivo", "Tarj. Débito", "Tarj. Crédito", "Transferencia")
            ],
        )
        self.assertEqual(sum(asignado.values(), Decimal("0.00")), Decimal("0.02"))
        self.assertTrue(all(monto > Decimal("0.00") for monto in asignado.values()))

        # Orden en $0 con varios pagos en $0: nunca se divide en varias filas.
        asignado_cero, dividido_cero = imputar_pagos_orden(
            Decimal("0.00"),
            "Efectivo",
            [
                {"metodo_pago": "Efectivo", "monto": Decimal("0.00")},
                {"metodo_pago": "Tarj. Débito", "monto": Decimal("0.00")},
            ],
        )
        self.assertEqual(asignado_cero, {"Efectivo": Decimal("0.00")})
        self.assertFalse(dividido_cero)
        self.assertEqual(sum(asignado_cero.values(), Decimal("0.00")), Decimal("0.00"))

    def test_casos_borde_resumen_dia_queries_escape_y_duplicados(self):
        # Pagos duplicados del mismo método en una orden -> una sola entrada.
        duplicado = self.crear_orden("Efectivo", "5000.00", cliente="Duplicado")
        Pago.objects.create(
            restaurante=self.tenant, orden=duplicado, metodo_pago="Efectivo",
            monto=Decimal("3000.00"),
        )
        Pago.objects.create(
            restaurante=self.tenant, orden=duplicado, metodo_pago="Efectivo",
            monto=Decimal("2000.00"),
        )
        self.crear_orden("Tarj. Débito", "4000.00", cliente="   ")
        self.crear_orden(
            "Tarj. Crédito", "1000.00", cliente="<script>alert(1)</script>",
            descuento="-500.00", descuento_promocion="-300.00",
        )

        resp = self.client.get(self.url())
        self.assertEqual(resp.status_code, 200, resp.content)
        desglose = self._desglose(resp)

        efectivo = desglose["Efectivo"]
        self.assertEqual(efectivo["cantidad"], 1)
        self.assertEqual(efectivo["total"], Decimal("5000.00"))
        self.assertFalse(efectivo["ordenes"][0]["es_pago_dividido"])

        debito = desglose["Tarj. Débito"]
        self.assertEqual(debito["ordenes"][0]["cliente"], "Sin nombre")

        credito = desglose["Tarj. Crédito"]
        self.assertEqual(credito["ordenes"][0]["descuento_total"], Decimal("0.00"))
        self.assertFalse(credito["ordenes"][0]["tiene_descuento"])

        html = resp.content.decode("utf-8")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)

        # El servicio resuelve día + pagos en 2 consultas y sin tenant no consulta.
        with self.assertNumQueries(2):
            resumen = construir_resumen_dia_pagos(self.tenant, self.hoy)
        self.assertEqual(resumen["cantidad_total"], 3)
        self.assertEqual(resumen["total_dia"], Decimal("10000.00"))
        with self.assertNumQueries(0):
            vacio = construir_resumen_dia_pagos(None, self.hoy)
        self.assertEqual(vacio, {
            "desglose_pagos": [],
            "total_dia": Decimal("0.00"),
            "cantidad_total": 0,
            "tiene_pagos_divididos": False,
        })


class EstilosResumenDiaTests(TestCase):
    CSS_PATH = "Menu/static/Menu/css/app.v2.min.css"
    TEMPLATE_PATH = "Menu/templates/Menu/resumen_dia.html"

    def _leer(self):
        with open(self.CSS_PATH, encoding="utf-8") as fh:
            css = fh.read()
        with open(self.TEMPLATE_PATH, encoding="utf-8") as fh:
            html = fh.read()
        return css, html

    def test_plantilla_sin_clases_prohibidas(self):
        _css, html = self._leer()
        self.assertNotIn("backdrop-blur", html)
        self.assertNotIn("animate-pulse", html)

    def test_clases_utilitarias_existen_en_css_compilado(self):
        css, _html = self._leer()
        for clase in [
            "max-w-2xl",
            "mx-auto",
            "bg-white",
            "rounded-xl",
            "shadow-sm",
            "p-6",
            "text-3xl",
            "font-black",
            "text-slate-900",
            "text-slate-500",
            "text-xs",
            "uppercase",
            "tracking-wider",
            "divide-y",
            "divide-slate-100",
            "items-center",
            "justify-between",
            "py-3",
            "text-emerald-600",
            "text-right",
            "font-bold",
            "border-slate-200",
            "mt-6",
            "gap-2",
            "text-sm",
            "inline-flex",
            "text-slate-700",
            "hover:bg-slate-100".replace(":", "\\:"),
            "px-3",
            "rounded-lg",
            "text-lg",
            "text-slate-400",
            "whitespace-nowrap",
            "py-5",
            "border-t",
            "pt-3",
            "mb-4",
            "mt-3",
            "w-full",
            "flex-1",
            "block",
            "text-slate-800",
            "border-slate-300",
            "cursor-pointer",
            "hover:bg-slate-100".replace(":", "\\:"),
            "dish-desc",
            "dish-chevron",
            "w-4",
            "h-4",
            "transition-transform",
            "bg-slate-50",
            "hover:bg-slate-50".replace(":", "\\:"),
            "pl-3",
            "pr-2",
            "py-1.5".replace(".", "\\."),
            "py-0.5".replace(".", "\\."),
            "px-2",
            "mt-2",
            "mb-1",
            "max-h-96",
            "overflow-y-auto",
            "cv-auto-row",
            "items-start",
            "min-w-0",
            "shrink-0",
            "truncate",
            "flex-wrap",
            "gap-1.5".replace(".", "\\."),
            "gap-3",
            "font-mono",
            "text-[11px]".replace("[", "\\[").replace("]", "\\]"),
            "font-medium",
            "rounded-full",
            "border-slate-100",
            "text-slate-600",
            "bg-sky-50",
            "text-sky-700",
            "border-sky-200",
            "bg-amber-50",
            "text-amber-700",
            "border-amber-200",
            "bg-indigo-50",
            "text-indigo-700",
            "border-indigo-200",
            "select-none",
            "py-2",
        ]:
            with self.subTest(clase=clase):
                self.assertIn(f".{clase}", css)
