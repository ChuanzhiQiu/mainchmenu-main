"""Pruebas de la evolución diaria de delivery por plataforma (WU1)."""

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.test import Client
from django.utils import timezone

from Menu.models import Orden
from Menu.services.analisis_service import (
    CANALES_DELIVERY,
    comparativa_anual_vacia,
    construir_comparativa_anual,
    construir_evolucion_delivery,
    evolucion_delivery_vacia,
)
from Menu.tests.test_data_analisis_desglose import DesgloseBaseTestCase


class EvolucionDeliveryPlataformasTests(DesgloseBaseTestCase):
    def _seed_delivery(self):
        self.crear_orden(
            "Efectivo", "5000.00", fecha=self.hoy, canal_venta=Orden.CANAL_UBER_EATS
        )
        self.crear_orden(
            "Efectivo", "3000.00", fecha=self.antier, canal_venta=Orden.CANAL_UBER_EATS
        )
        self.crear_orden(
            "Efectivo", "2000.00", fecha=self.hoy, canal_venta=Orden.CANAL_PEDIDOS_YA
        )
        self.crear_orden(
            "Efectivo", "4000.00", fecha=self.ayer, canal_venta=Orden.CANAL_DELIVERY
        )

    def test_eje_diario_unificado_plataformas_y_cuadre(self):
        self._seed_delivery()
        resp = self.client.get(self.url_rango(self.antier, self.hoy))
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context

        labels = json.loads(ctx["delivery_tiempo_labels"])
        data = json.loads(ctx["delivery_tiempo_data"])
        payload = json.loads(ctx["delivery_plataformas_json"])
        self.assertEqual(
            labels,
            [self.antier.isoformat(), self.ayer.isoformat(), self.hoy.isoformat()],
        )
        self.assertEqual(payload["labels"], labels)
        # Cada día suma las tres plataformas; días sin pedidos se rellenan con 0.
        self.assertEqual(data, [3000.0, 4000.0, 7000.0])
        self.assertEqual(payload["total"]["pedidos"], [1, 1, 2])
        for i, total_dia in enumerate(payload["total"]["totales"]):
            self.assertEqual(sum(s["totales"][i] for s in payload["series"]), total_dia)

        self.assertEqual(ctx["total_ubereats"], 8000.0)
        self.assertEqual(ctx["count_ubereats"], 2)
        self.assertEqual(ctx["total_peya"], 2000.0)
        self.assertEqual(ctx["count_peya"], 1)
        self.assertEqual(ctx["total_delivery_propio"], 4000.0)
        self.assertEqual(ctx["count_delivery_propio"], 1)
        self.assertEqual(
            ctx["total_ubereats"] + ctx["total_peya"] + ctx["total_delivery_propio"],
            ctx["total_delivery_facturado"],
        )

        por_codigo = {p["codigo"]: p for p in ctx["delivery_plataformas_resumen"]}
        self.assertEqual(
            [p["codigo"] for p in ctx["delivery_plataformas_resumen"]],
            list(CANALES_DELIVERY),
        )
        self.assertEqual(
            por_codigo[Orden.CANAL_UBER_EATS]["porcentaje"], Decimal("57.14")
        )
        self.assertEqual(
            por_codigo[Orden.CANAL_UBER_EATS]["ticket_promedio"], Decimal("4000.00")
        )
        self.assertEqual(
            por_codigo[Orden.CANAL_PEDIDOS_YA]["porcentaje"], Decimal("14.29")
        )
        self.assertEqual(
            por_codigo[Orden.CANAL_DELIVERY]["porcentaje"], Decimal("28.57")
        )

    def test_excluye_no_delivery_estados_rango_y_otro_tenant(self):
        self._seed_delivery()
        self.crear_orden(
            "Efectivo", "9000.00", fecha=self.hoy, canal_venta=Orden.CANAL_LOCAL
        )
        self.crear_orden(
            "Efectivo", "9000.00", fecha=self.hoy, canal_venta=Orden.CANAL_WHATSAPP
        )
        self.crear_orden(
            "Efectivo",
            "9000.00",
            fecha=self.hoy,
            estado=Orden.ESTADO_EN_CURSO,
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        self.crear_orden(
            "Efectivo",
            "9000.00",
            fecha=self.hoy,
            estado=Orden.ESTADO_ELIMINADA,
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        self.crear_orden(
            "Efectivo",
            "9000.00",
            fecha=self.fuera_rango,
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        self.crear_orden(
            "Efectivo",
            "9000.00",
            fecha=self.hoy,
            tenant=self.otro,
            canal_venta=Orden.CANAL_UBER_EATS,
        )

        ctx = self.client.get(self.url_rango(self.antier, self.hoy)).context
        self.assertEqual(ctx["total_delivery_facturado"], 14000.0)
        self.assertEqual(ctx["total_delivery_pedidos"], 4)
        self.assertEqual(ctx["total_ubereats"], 8000.0)
        self.assertEqual(ctx["total_delivery_propio"], 4000.0)

    def test_periodo_vacio_y_restaurante_none(self):
        resp = self.client.get(self.url_rango(self.hoy, self.hoy))
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        payload = json.loads(ctx["delivery_plataformas_json"])
        self.assertEqual(payload, evolucion_delivery_vacia()["payload_json"])
        self.assertEqual(len(payload["series"]), 3)
        self.assertEqual(ctx["delivery_tiempo_labels"], "[]")
        self.assertEqual(ctx["total_delivery_propio"], 0.0)
        self.assertEqual(ctx["count_delivery_propio"], 0)

        vacia = construir_evolucion_delivery(
            Orden.objects.filter(restaurante=self.tenant), None
        )
        self.assertEqual(vacia, evolucion_delivery_vacia())

    def test_fecha_invalida_devuelve_json_seguro_vacio(self):
        self._seed_delivery()
        resp = self.client.get(
            self.url() + "?fecha_inicio=no-es-fecha&fecha_fin=no-es-fecha"
        )
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.context["delivery_plataformas_json"])
        self.assertEqual(payload["labels"], [])
        self.assertEqual(resp.context["total_delivery_propio"], 0.0)
        self.assertEqual(len(payload["series"]), 3)

    def test_ruta_canonica_y_legacy_consistentes(self):
        self._seed_delivery()
        canon = self.client.get(self.url(self.tenant)).context
        legacy = self.client.get("/data_analisis/").context
        self.assertEqual(
            json.loads(canon["delivery_plataformas_json"]),
            json.loads(legacy["delivery_plataformas_json"]),
        )
        for clave in (
            "total_ubereats",
            "total_peya",
            "delivery_tiempo_labels",
            "delivery_tiempo_data",
        ):
            self.assertEqual(canon[clave], legacy[clave])

    def test_construir_evolucion_ejecuta_una_sola_consulta(self):
        self._seed_delivery()
        queryset = Orden.objects.filter(
            restaurante=self.tenant, estado=Orden.ESTADO_COMPLETADA
        )
        with self.assertNumQueries(1):
            evolucion = construir_evolucion_delivery(queryset, self.tenant)
        self.assertEqual(evolucion["total_delivery_pedidos"], 4)

    def test_reconciliacion_decimal_con_centavos(self):
        self.crear_orden(
            "Efectivo", "0.10", fecha=self.hoy, canal_venta=Orden.CANAL_UBER_EATS
        )
        self.crear_orden(
            "Efectivo", "0.20", fecha=self.hoy, canal_venta=Orden.CANAL_PEDIDOS_YA
        )
        self.crear_orden(
            "Efectivo", "0.30", fecha=self.hoy, canal_venta=Orden.CANAL_DELIVERY
        )
        ordenes = Orden.objects.filter(
            restaurante=self.tenant, estado=Orden.ESTADO_COMPLETADA
        )
        ev = construir_evolucion_delivery(ordenes, self.tenant)
        self.assertEqual(
            sum(p["total"] for p in ev["resumen_plataformas"]),
            ev["total_delivery_clp"],
        )
        self.assertEqual(ev["total_delivery_clp"], Decimal("0.60"))


class ComparativaAnualTests(DesgloseBaseTestCase):
    HOY = date(2026, 6, 15)
    _yoy = staticmethod(construir_comparativa_anual)

    def _o(self, monto, fecha, **kwargs):
        self.crear_orden("Efectivo", monto, fecha=fecha, **kwargs)

    def test_dos_anios_series_variaciones_y_rango_independiente(self):
        datos = "2024-01-10:10000,2024-01-20:5000,2024-02-15:20000"
        datos += ",2025-01-10:12000,2025-02-10:15000,2025-02-11:15000"
        datos += ",2025-03-05:9000"
        for par in datos.split(","):
            f, m = par.split(":")
            self._o(m + ".00", date.fromisoformat(f))
        c = self._yoy(self.tenant, anio_a=2024, anio_b=2025, hoy=self.HOY)
        ra, rb = c["resumen_a"], c["resumen_b"]
        self.assertEqual(ra["total"], Decimal("35000.00"))
        self.assertEqual(ra["ticket_promedio"], Decimal("11666.67"))
        self.assertEqual(ra["pedidos"], 3)
        self.assertEqual(rb["total"], Decimal("51000.00"))
        self.assertEqual(rb["ticket_promedio"], Decimal("12750.00"))
        ene, feb, mar, abr = c["meses"][:4]
        self.assertEqual(ene["ticket_a"], Decimal("7500.00"))
        self.assertEqual(ene["variacion"]["porcentaje"], Decimal("-20.00"))
        self.assertEqual(feb["variacion"]["porcentaje"], Decimal("50.00"))
        self.assertIsNone(mar["variacion"]["porcentaje"])
        self.assertEqual(abr["variacion"]["tendencia"], "flat")
        vt, vp, vtk = (
            c["variacion_total"],
            c["variacion_pedidos"],
            c["variacion_ticket"],
        )
        self.assertEqual(vt["porcentaje"], Decimal("45.71"))
        self.assertEqual(vp["porcentaje"], Decimal("33.33"))
        self.assertEqual(vtk["porcentaje"], Decimal("9.29"))
        self.assertIsInstance(vt["porcentaje"], Decimal)
        self.assertEqual(c["mejor_mes_b"]["mes"], 2)
        me = c["payload_json"]["mensual"]
        ac = c["payload_json"]["acumulado"]
        self.assertEqual(me["clp"]["a"][:3], [15000.0, 20000.0, 0.0])
        self.assertEqual(me["clp"]["b"][:3], [12000.0, 30000.0, 9000.0])
        self.assertEqual(ac["clp"]["a"][:3], [15000.0, 35000.0, 35000.0])
        self.assertEqual(ac["clp"]["b"][:3], [12000.0, 42000.0, 51000.0])
        self.assertEqual(ac["pedidos"]["b"][:3], [1, 3, 4])
        self.assertEqual(ac["ticket"]["a"][:2], [7500.0, 11666.67])
        qs = "?fecha_inicio=2025-02-01&fecha_fin=2025-02-28"
        r = self.client.get(self.url() + qs)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["total_ordenes_completadas"], 2)
        b = r.context["comparativa_anual"]["resumen_b"]["total"]
        self.assertEqual(b, Decimal("51000.00"))

    def test_anio_base_mayor_que_comparado(self):
        self._o("5000.00", date(2024, 1, 10))
        self._o("12000.00", date(2025, 1, 10))
        c = self._yoy(self.tenant, anio_a=2025, anio_b=2024, hoy=date(2026, 6, 15))
        total_2025 = c["resumen_a"]["total"]
        total_2024 = c["resumen_b"]["total"]
        self.assertEqual(c["variacion_total"]["diferencia"], total_2024 - total_2025)
        self.assertEqual(c["variacion_total"]["tendencia"], "down")

    def test_meses_futuros_y_mes_en_curso(self):
        self._o("10000.00", date(2025, 1, 10))
        self._o("20000.00", date(2026, 1, 10))
        self._o("15000.00", date(2026, 6, 1))
        c = self._yoy(self.tenant, anio_a=2025, anio_b=2026, hoy=self.HOY)
        p = c["payload_json"]
        self.assertTrue(c["meses"][5]["en_curso_b"])
        self.assertIsNotNone(c["meses"][1]["variacion"])
        self.assertEqual(p["mensual"]["clp"]["b"][1], 0.0)
        self.assertEqual(p["acumulado"]["clp"]["b"][1], 20000.0)
        for i in range(6, 12):
            self.assertTrue(c["meses"][i]["futuro_b"])
            self.assertIsNone(c["meses"][i]["variacion"])
            for s in ("mensual", "acumulado"):
                for k in ("clp", "pedidos", "ticket"):
                    self.assertIsNone(p[s][k]["b"][i])

    def test_ytd_corte_y_bisiesto(self):
        datos = "2023-01-10:10000,2023-02-20:5000,2023-03-01:9999"
        datos += ",2024-01-15:20000,2024-02-29:8000,2024-03-01:7000"
        for par in datos.split(","):
            f, m = par.split(":")
            self._o(m + ".00", date.fromisoformat(f))
        hoy = date(2024, 2, 29)
        c = self._yoy(self.tenant, anio_a=2023, anio_b=2024, hoy=hoy)
        y = c["ytd"]
        self.assertTrue(y["activo"])
        self.assertEqual(y["corte_display"], "29/02")
        self.assertEqual((y["total_a"], y["pedidos_a"]), (Decimal("15000.00"), 2))
        self.assertEqual((y["total_b"], y["pedidos_b"]), (Decimal("28000.00"), 2))
        self.assertEqual(y["variacion_total"]["porcentaje"], Decimal("86.67"))
        self.assertEqual(y["variacion_pedidos"]["tendencia"], "flat")
        self.assertEqual(c["resumen_b"]["total"], Decimal("35000.00"))
        pasados = self._yoy(self.tenant, anio_a=2022, anio_b=2023, hoy=hoy)
        self.assertEqual(pasados["ytd"], {"activo": False})

    def test_canal_filtros_y_fallback(self):
        vals = {
            Orden.CANAL_UBER_EATS: ("10.00", "20.00"),
            Orden.CANAL_PEDIDOS_YA: ("5.00", "4.00"),
            Orden.CANAL_DELIVERY: ("3.00", "1.00"),
            Orden.CANAL_LOCAL: ("7.00", "9.00"),
            Orden.CANAL_WHATSAPP: ("2.00", "5.00"),
        }
        for canal, (m24, m25) in vals.items():
            self._o(m24, date(2024, 1, 10), canal_venta=canal)
            self._o(m25, date(2025, 1, 10), canal_venta=canal)
        self._o("5.00", date(2023, 1, 10))
        kw = {"anio_a": 2024, "anio_b": 2025, "hoy": self.HOY}
        d = self._yoy(self.tenant, canal="delivery", **kw)
        self.assertEqual(d["resumen_a"]["total"], Decimal("18.00"))
        self.assertEqual(d["resumen_b"]["total"], Decimal("25.00"))
        self.assertEqual(d["canal_label"], "Delivery (todas las plataformas)")
        self.assertEqual(d["anios_con_datos"], [2025, 2024, 2023])
        u = self._yoy(self.tenant, canal=Orden.CANAL_UBER_EATS, **kw)
        self.assertEqual(u["resumen_a"]["total"], Decimal("10.00"))
        self.assertEqual(u["resumen_b"]["total"], Decimal("20.00"))
        self.assertEqual(u["canal_label"], "Uber Eats")
        h = self._yoy(self.tenant, canal="hack", **kw)
        self.assertEqual(h["canal"], "todos")
        self.assertEqual(h["resumen_a"]["total"], Decimal("27.00"))
        self.assertEqual(h["resumen_b"]["total"], Decimal("39.00"))

    def test_multitenancy_estados_y_restaurante_none(self):
        datos = "A:2024:10000,A:2025:20000,B:2024:9000,B:2025:9000,B:2021:1000"
        for item in datos.split(","):
            t, anio, monto = item.split(":")
            tenant = self.tenant if t == "A" else self.otro
            self._o(monto + ".00", date(int(anio), 5, 10), tenant=tenant)
        for estado in (Orden.ESTADO_EN_CURSO, Orden.ESTADO_ELIMINADA):
            self._o("50000.00", date(2025, 5, 10), estado=estado)
        c = self._yoy(self.tenant, anio_a=2024, anio_b=2025, hoy=self.HOY)
        self.assertEqual(c["resumen_a"]["total"], Decimal("10000.00"))
        self.assertEqual(c["resumen_b"]["total"], Decimal("20000.00"))
        self.assertEqual(c["anios_con_datos"], [2025, 2024])
        vacia = comparativa_anual_vacia(anio_a=2024, anio_b=2025, hoy=self.HOY)
        self.assertEqual(self._yoy(None, anio_a=2024, anio_b=2025, hoy=self.HOY), vacia)

    def test_defaults_solo_un_anio_sin_datos_y_mismo_anio(self):
        for anio, monto in ((2023, "10000.00"), (2024, "5000.00"), (2025, "20000.00")):
            self._o(monto, date(anio, 2, 10))
        c = self._yoy(self.tenant, hoy=self.HOY)
        self.assertEqual(
            (c["anio_a"], c["anio_b"], c["solo_un_anio"]), (2024, 2025, False)
        )
        self.assertEqual(c["anios_con_datos"], [2025, 2024, 2023])
        self.assertEqual(c["resumen_a"]["total"], Decimal("5000.00"))
        self.assertEqual(c["resumen_b"]["total"], Decimal("20000.00"))
        vacio = self._yoy(self.otro, hoy=self.HOY)
        self.assertEqual((vacio["tiene_datos"], vacio["anios_con_datos"]), (False, []))
        self._o("8000.00", date(2025, 3, 10), tenant=self.otro)
        u = self._yoy(self.otro, hoy=self.HOY)
        self.assertEqual(
            (u["solo_un_anio"], u["anio_a"], u["anio_b"], u["anios_con_datos"]),
            (True, 2024, 2025, [2025]),
        )
        self.assertEqual(u["resumen_b"]["total"], Decimal("8000.00"))
        m = self._yoy(self.tenant, anio_a=2025, anio_b=2025, hoy=self.HOY)
        self.assertTrue(m["mismo_anio"])
        self.assertEqual(m["ytd"], {"activo": False})
        self.assertEqual(m["resumen_a"]["total"], m["resumen_b"]["total"])

    def test_get_parametros_invalidos_y_fecha_invalida(self):
        self._o("12000.00", date(2025, 3, 10))
        self._o("7000.00", self.hoy)
        r = self.client.get(self.url() + "?anio_a=abc&anio_b=def&yoy_canal=hack")
        self.assertEqual(r.status_code, 200)
        ctx = r.context
        self.assertGreaterEqual(ctx["total_ordenes_completadas"], 1)
        self.assertEqual(ctx["comparativa_anual"]["canal"], "todos")
        self.assertIsInstance(ctx["comparativa_anual"]["anio_a"], int)
        self.assertIsInstance(json.loads(ctx["comparativa_anual_json"]), dict)
        qs = "?fecha_inicio=no-es-fecha&fecha_fin=no-es-fecha"
        rf = self.client.get(self.url() + qs)
        self.assertEqual(rf.status_code, 200)
        self.assertFalse(rf.context["comparativa_anual"]["tiene_datos"])
        self.assertEqual(
            json.loads(rf.context["comparativa_anual_json"]),
            comparativa_anual_vacia(hoy=timezone.localdate())["payload_json"],
        )

    def test_conteo_consultas(self):
        self._o("10000.00", date(2024, 2, 10))
        self._o("20000.00", date(2025, 2, 10))
        with self.assertNumQueries(3):
            activa = self._yoy(
                self.tenant, anio_a=2024, anio_b=2025, hoy=date(2025, 6, 15)
            )
        self.assertTrue(activa["ytd"]["activo"])
        with self.assertNumQueries(2):
            inactiva = self._yoy(self.tenant, anio_a=2022, anio_b=2023, hoy=self.HOY)
        self.assertFalse(inactiva["ytd"]["activo"])


class DataAnalisisMejorasUiTests(DesgloseBaseTestCase):
    """UI, HTML, XSS, guardia Opera, RBAC y años Unicode del panel."""

    MODULE_IDS = (
        "resumen-general",
        "desglose-periodo",
        "evolucion-delivery",
        "evolucion-ingresos",
        "horas-punta",
        "top-platos",
        "pagos-canales",
        "comparativa-anual",
        "ventas-por-item",
    )

    def _get(self, url=None):
        resp = self.client.get(url or self.url())
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode("utf-8")

    def test_modulos_colapsables_y_boton_global(self):
        html = self._get()
        self.assertIn('id="btn-toggle-all-modules"', html)
        for module_id in self.MODULE_IDS:
            with self.subTest(module=module_id):
                self.assertIn(f'data-module-id="{module_id}"', html)
                self.assertIn(f'data-module-toggle="{module_id}"', html)
                self.assertIn(
                    f'data-module-toggle="{module_id}" aria-expanded="true"', html
                )
                self.assertIn(f'id="panel-{module_id}"', html)

    def test_delivery_ui_plataformas_controles_y_estado_vacio(self):
        self.crear_orden(
            "Efectivo", "5000.00", fecha=self.hoy, canal_venta=Orden.CANAL_UBER_EATS
        )
        self.crear_orden(
            "Efectivo", "3000.00", fecha=self.ayer, canal_venta=Orden.CANAL_PEDIDOS_YA
        )
        self.crear_orden(
            "Efectivo", "4000.00", fecha=self.ayer, canal_venta=Orden.CANAL_DELIVERY
        )
        html = self._get(self.url_rango(self.antier, self.hoy))
        for label in ("Uber Eats", "Pedidos Ya", "Delivery Propio"):
            self.assertIn(label, html)
        for attr in (
            'data-delivery-view="plataformas"',
            'data-delivery-view="total"',
            'data-delivery-metric="totales"',
            'data-delivery-metric="pedidos"',
            'id="chartDeliveryTiempo"',
            "Delivery Propio incluye despacho propio",
        ):
            self.assertIn(attr, html)
        for filtro in ("todas", "UberEats", "PedidosYa", "Delivery"):
            self.assertIn(f'data-delivery-filter="{filtro}"', html)

        vacio = self._get(self.url_rango(self.fuera_rango, self.fuera_rango))
        self.assertIn("No hay ventas de delivery en el rango seleccionado.", vacio)
        self.assertNotIn("Delivery Propio incluye despacho propio", vacio)

    def test_yoy_ui_preservacion_parametros_kpis_y_banners(self):
        self.crear_orden("Efectivo", "10000.00", fecha=date(2024, 1, 10))
        self.crear_orden("Efectivo", "4000.00", fecha=date(2025, 1, 10))
        self.crear_orden("Efectivo", "5000.00", fecha=date(2025, 2, 10))
        qs = (
            "?fecha_inicio=2025-01-01&fecha_fin=2025-02-28"
            "&anio_a=2024&anio_b=2025&yoy_canal=Local"
        )
        resp = self.client.get(self.url() + qs)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn('id="comparativa-anual"', html)
        self.assertIn('action="#comparativa-anual"', html)
        self.assertIn(
            '<input type="hidden" name="fecha_inicio" value="2025-01-01">', html
        )
        self.assertIn('<input type="hidden" name="fecha_fin" value="2025-02-28">', html)
        self.assertIn('<input type="hidden" name="anio_a" value="2024">', html)
        self.assertIn('<input type="hidden" name="anio_b" value="2025">', html)
        self.assertIn('<input type="hidden" name="yoy_canal" value="Local">', html)
        self.assertIn('id="chartYoYEvolucion"', html)
        self.assertIn('id="chartYoYDiferencia"', html)
        self.assertIn("yoy-metric-btn", html)
        self.assertIn("yoy-mode-btn", html)
        self.assertIn("-$6.000", html)
        self.assertNotIn("$-6.000", html)
        yoy_tabla = html.split('id="titulo-comparativa-mensual"', 1)[1]
        fila_feb = next(
            seg.split("</tr>")[0]
            for seg in re.split(r"<tr\b[^>]*>", yoy_tabla)[1:]
            if "Febrero" in seg
        )
        self.assertIn("N/A", fila_feb)

        mismo = self._get(self.url() + "?anio_a=2025&anio_b=2025")
        self.assertIn("Estás comparando el mismo año", mismo)

        invalido = self._get(self.url() + "?anio_a=abc&anio_b=%C2%B2&yoy_canal=hack")
        self.assertNotIn('value="abc"', invalido)
        self.assertNotIn('value="hack"', invalido)
        self.assertNotIn("²", invalido)
        self.assertIn('<input type="hidden" name="anio_a" value="2024">', invalido)
        self.assertIn('<input type="hidden" name="anio_b" value="2025">', invalido)
        self.assertIn('<input type="hidden" name="yoy_canal" value="todos">', invalido)

    def test_yoy_ui_solo_un_anio_y_ytd(self):
        vacio = self._get()
        self.assertIn("No hay ventas completadas registradas para comparar", vacio)
        self.crear_orden("Efectivo", "7000.00", fecha=date(self.hoy.year, 1, 1))
        html = self._get()
        self.assertIn("Solo existen ventas completadas en", html)
        self.assertIn("Mismo corte", html)

    def test_plantilla_sin_operadores_opera_ni_backdrop_blur(self):
        ruta = (
            Path(__file__).resolve().parent.parent
            / "templates"
            / "Menu"
            / "data_analisis.html"
        )
        plantilla = ruta.read_text(encoding="utf-8")
        self.assertEqual(
            len(re.findall(r"<script\b", plantilla)),
            len(re.findall(r"</script>", plantilla)),
        )
        self.assertEqual(
            len(re.findall(r"<style\b", plantilla)),
            len(re.findall(r"</style>", plantilla)),
        )
        self.assertNotIn("WU4_YOY_", plantilla)
        for prohibido in ("?.", "??", "Object.hasOwn", "replaceAll", "backdrop-blur"):
            self.assertNotIn(prohibido, plantilla)

    def test_rbac_parametros_yoy_bloqueados_para_anonimo(self):
        anonimo = Client()
        url_tenant = (
            f"/r/{self.tenant.slug}/analisis/"
            "?anio_a=2024&anio_b=2025&yoy_canal=delivery"
        )
        rutas = (url_tenant, "/data_analisis/?anio_a=2024&anio_b=2025")
        for url in rutas:
            with self.subTest(url=url):
                resp = anonimo.get(url)
                self.assertEqual(resp.status_code, 302)
