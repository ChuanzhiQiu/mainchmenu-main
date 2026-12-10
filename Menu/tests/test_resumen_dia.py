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
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from Menu.models import Orden, Restaurante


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
                    tenant=None, fecha=None):
        orden = Orden.objects.create(
            restaurante=tenant or self.tenant,
            cliente="Cliente Resumen",
            tipo_pago=tipo_pago,
            estado=estado,
            monto_total=Decimal(monto),
        )
        # `fecha` es auto_now_add: se sobrescribe vía UPDATE para simular días previos.
        if fecha is not None:
            Orden.objects.filter(pk=orden.pk).update(fecha=fecha)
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

        resp = self.client.get(self.url() + "?fecha=%s" % self.ayer.isoformat())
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
        self.assertContains(resp, "?fecha=%s" % (self.ayer - timedelta(days=1)).isoformat())
        self.assertContains(resp, "?fecha=%s" % self.hoy.isoformat())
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
        resp = self.client.get(self.url() + "?fecha=%s" % self.manana.isoformat())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["fecha_seleccionada"], self.hoy)
        self.assertTrue(resp.context["es_hoy"])
        self.assertIsNone(resp.context["fecha_siguiente"])
        self.assertEqual(resp.context["total_dia"], Decimal("2500.00"))

    def test_dia_anterior_sin_ventas_muestra_cero(self):
        self.crear_orden("Efectivo", "2500.00")
        resp = self.client.get(self.url() + "?fecha=%s" % self.ayer.isoformat())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.context["total_dia"], Decimal("0.00"))
        self.assertEqual(resp.context["desglose_pagos"], [])
        self.assertContains(resp, "No hay ventas completadas para el %s."
                            % self.ayer.strftime("%d/%m/%Y"))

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
        self.assertContains(resp, "No hay ventas completadas para el %s"
                            % self.hoy.strftime("%d/%m/%Y"))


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
        ]:
            with self.subTest(clase=clase):
                self.assertIn(f".{clase}", css)
