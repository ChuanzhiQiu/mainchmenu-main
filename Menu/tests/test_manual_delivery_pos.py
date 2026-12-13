"""
TDD Fase 2: delivery manual desde el POS con precios por canal, promociones
y bloqueo estricto del cajón de efectivo.

Cubre:
1. Cajero (no staff) con ``TurnoCaja`` abierto puede crear órdenes UberEats,
   PedidosYa y Delivery propio cuando ``modulo_delivery=True``.
2. Blindaje de caja: UberEats/PedidosYa fuerzan ``tipo_pago='Delivery'`` y
   ``tipo_servicio='delivery'`` aunque el cliente envíe ``'Efectivo'``.
3. Descuento manual (``Decimal``) + promociones por canal (``2X1``, ``%``,
   ``PRECIO_PROMO``) aplicadas a platos y menús, con total clampado a >= 0.
4. ``modulo_delivery=False`` sigue bloqueando canales de delivery (403) y
   ocultándolos del POS.
5. APIs de price tiers de plato y de menú: ``Decimal``, promociones válidas,
   rechazo de valores inválidos (400) y aislamiento cross-tenant (404).
"""

import json
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import (
    Cajero,
    Categoria,
    Insumo,
    Menu as MenuCombo,
    MenuPrecioCanal,
    Orden,
    OrdenItem,
    Plato,
    PlatoPrecioCanal,
    RecetaItem,
    Restaurante,
    TurnoCaja,
)
from Menu.services.inventory_service import descontar_stock_orden


class ManualDeliveryBaseTestCase(TestCase):
    """Tenant A con cajero + turno abierto, tenant B para pruebas cross-tenant."""

    def setUp(self):
        self.client = self.client_class()

        self.tenant = Restaurante.objects.create(
            nombre="Delivery Manual A", slug="delivery-manual-a"
        )
        self.otro = Restaurante.objects.create(
            nombre="Delivery Manual B", slug="delivery-manual-b"
        )

        self.cajero = Cajero.objects.create(
            restaurante=self.tenant,
            nombre="Cajero Turno",
            codigo_empleado="CAJ-DLV",
        )
        self.cajero.set_pin("1234")
        self.cajero.save()

        self.turno = TurnoCaja.objects.create(
            restaurante=self.tenant,
            cajero=self.cajero,
            estado=TurnoCaja.ESTADO_ABIERTO,
        )

        self.plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Churrasco Italiano", valor=Decimal("7000.00")
        )
        self.plato_otro = Plato.objects.create(
            restaurante=self.otro, nombre="Plato Tenant B", valor=Decimal("5000.00")
        )
        self.menu_otro = MenuCombo.objects.create(
            restaurante=self.otro, nombre="Menu Tenant B", precio_menus=Decimal("6000.00")
        )

        self.admin = User.objects.create_superuser(
            username="delivery_admin", password="password123", email="dlv@test.cl"
        )
        self.activar_sesion(self.tenant)

    # ------------------------------------------------------------------ helpers
    def activar_sesion(self, tenant, con_turno=True):
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        if con_turno:
            session["cajero_id"] = self.cajero.id
            session["turno_id"] = self.turno.id
        else:
            session.pop("cajero_id", None)
            session.pop("turno_id", None)
        session.pop("cajero_bloqueado", None)
        session.save()

    def post_orden(self, **overrides):
        payload = {
            "cliente": "Cliente Delivery",
            "items": [{"tipo": "plato", "id": self.plato.id, "cantidad": 1}],
        }
        payload.update(overrides)
        return self.client.post(
            f"/r/{self.tenant.slug}/pedidos/crear/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def orden_creada(self, resp):
        return Orden.all_objects.get(id=resp.json()["orden_id"])


class CajeroPuedeCrearDeliveryManualTests(ManualDeliveryBaseTestCase):
    def test_cajero_crea_orden_ubereats(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_UBER_EATS)
        self.assertEqual(resp.status_code, 201, resp.content)
        orden = self.orden_creada(resp)
        self.assertEqual(orden.canal_venta, Orden.CANAL_UBER_EATS)
        self.assertEqual(orden.cajero_id, self.cajero.id)
        self.assertEqual(orden.turno_id, self.turno.id)

    def test_cajero_crea_orden_pedidosya(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_PEDIDOS_YA)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self.orden_creada(resp).canal_venta, Orden.CANAL_PEDIDOS_YA)

    def test_cajero_crea_orden_delivery_propio(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_DELIVERY)
        self.assertEqual(resp.status_code, 201, resp.content)
        orden = self.orden_creada(resp)
        self.assertEqual(orden.canal_venta, Orden.CANAL_DELIVERY)
        self.assertEqual(orden.tipo_servicio, "delivery")

    def test_canal_invalido_devuelve_400(self):
        resp = self.post_orden(canal_venta="Rappi")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(resp.json()["success"])

    def test_cajero_sin_turno_abierto_no_puede_crear_delivery(self):
        self.activar_sesion(self.tenant, con_turno=False)
        resp = self.post_orden(canal_venta=Orden.CANAL_UBER_EATS)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("turno", resp.json()["message"].lower())


class BlindajeCajaTests(ManualDeliveryBaseTestCase):
    def test_ubereats_fuerza_pago_delivery_ignorando_efectivo(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_UBER_EATS, tipo_pago="Efectivo")
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.tipo_pago, Orden.CANAL_DELIVERY)
        self.assertEqual(orden.tipo_servicio, "delivery")
        self.assertEqual(self.turno.calcular_ventas_efectivo(), Decimal("0.00"))
        self.assertEqual(resp.json()["tipo_pago"], Orden.CANAL_DELIVERY)

    def test_pedidosya_fuerza_pago_delivery_ignorando_efectivo(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_PEDIDOS_YA, tipo_pago="Efectivo")
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.tipo_pago, Orden.CANAL_DELIVERY)
        self.assertEqual(orden.tipo_servicio, "delivery")
        self.assertEqual(self.turno.calcular_ventas_efectivo(), Decimal("0.00"))

    def test_delivery_propio_acepta_efectivo(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_DELIVERY, tipo_pago="Efectivo")
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.tipo_pago, "Efectivo")
        self.assertEqual(orden.tipo_servicio, "delivery")
        self.assertEqual(orden.monto_total, Decimal("7000.00"))
        self.assertEqual(self.turno.calcular_ventas_efectivo(), Decimal("7000.00"))

    def test_delivery_propio_sin_tipo_pago_usa_delivery(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_DELIVERY, tipo_pago="")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(self.orden_creada(resp).tipo_pago, Orden.CANAL_DELIVERY)

    def test_local_sin_tipo_pago_queda_pendiente_hasta_confirmar_en_kds(self):
        """El POS ya no envia `tipo_pago`: Local queda pendiente y se define en KDS."""
        resp = self.post_orden(canal_venta=Orden.CANAL_LOCAL)
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.canal_venta, Orden.CANAL_LOCAL)
        self.assertIsNone(orden.tipo_pago)

        # El ticket debe mostrar el placeholder mientras el pago este pendiente.
        ticket = self.client.get(
            f"/r/{self.tenant.slug}/api/ordenes/{orden.id}/datos-impresion/"
        )
        self.assertEqual(ticket.status_code, 200, ticket.content)
        self.assertEqual(ticket.json()["orden"]["tipo_pago"], "Por definir")

        # La confirmacion en KDS define el tipo de pago y completa la orden.
        confirm = self.client.post(
            f"/r/{self.tenant.slug}/pedidos/{orden.id}/confirmar/",
            data=json.dumps({"tipo_pago": "Tarj. Crédito", "descuento": 0}),
            content_type="application/json",
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)

        orden.refresh_from_db()
        self.assertEqual(orden.tipo_pago, "Tarj. Crédito")
        self.assertEqual(orden.estado, Orden.ESTADO_COMPLETADA)

    def test_tipo_pago_invalido_devuelve_400(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_DELIVERY, tipo_pago="Bitcoin")
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_descuento_negativo_devuelve_400(self):
        resp = self.post_orden(descuento="-100")
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_descuento_no_numerico_devuelve_400(self):
        resp = self.post_orden(descuento="abc")
        self.assertEqual(resp.status_code, 400, resp.content)


class PromocionesPorCanalTests(ManualDeliveryBaseTestCase):
    def setUp(self):
        super().setUp()
        self.insumo = Insumo.objects.create(
            restaurante=self.tenant,
            nombre="Carne Vacuno",
            stock_actual=Decimal("10.00"),
            stock_minimo=Decimal("1.00"),
            unidad_medida="unidad",
            costo_unitario=Decimal("1000.00"),
        )
        RecetaItem.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            insumo=self.insumo,
            cantidad=Decimal("1.00"),
        )
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Menu 1", precio_menus=Decimal("7000.00")
        )
        self.menu.platos.add(self.plato)

    def test_menu_2x1_ubereats_descuenta_promocion_y_stock(self):
        MenuPrecioCanal.all_objects.create(
            restaurante=self.tenant,
            menu=self.menu,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("8990.00"),
            tipo_promocion="2X1",
        )

        resp = self.post_orden(
            canal_venta=Orden.CANAL_UBER_EATS,
            items=[{"tipo": "menu", "id": self.menu.id, "cantidad": 2}],
        )
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        item = OrdenItem.all_objects.get(orden=orden)
        self.assertEqual(item.cantidad, 2)
        self.assertEqual(item.precio_unitario, Decimal("8990.00"))
        self.assertEqual(orden.descuento_promocion, Decimal("8990.00"))
        self.assertEqual(orden.descuento, Decimal("0.00"))
        self.assertEqual(orden.monto_total, Decimal("8990.00"))
        self.assertEqual(orden.calcular_total(), Decimal("8990.00"))
        self.assertEqual(resp.json()["descuento_manual"], "0.00")
        self.assertEqual(resp.json()["descuento_promocion"], "8990.00")
        self.assertEqual(resp.json()["descuento_total"], "8990.00")

        resultado = descontar_stock_orden(orden, restaurante_esperado=self.tenant)
        self.assertTrue(resultado["success"], resultado)
        self.insumo.refresh_from_db()
        self.assertEqual(self.insumo.stock_actual, Decimal("8.00"))

    def test_plato_descuento_pct_canal(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("10000.00"),
            tipo_promocion="DESCUENTO_PCT",
            valor_promocion=Decimal("25.00"),
        )

        resp = self.post_orden(canal_venta=Orden.CANAL_UBER_EATS, cantidad=None,
                               items=[{"tipo": "plato", "id": self.plato.id, "cantidad": 2}])
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento_promocion, Decimal("5000.00"))
        self.assertEqual(orden.descuento, Decimal("0.00"))
        self.assertEqual(orden.monto_total, Decimal("15000.00"))
        self.assertEqual(orden.calcular_total(), Decimal("15000.00"))

    def test_plato_precio_promo_canal(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_PEDIDOS_YA,
            precio=Decimal("9000.00"),
            tipo_promocion="PRECIO_PROMO",
            valor_promocion=Decimal("7000.00"),
        )

        resp = self.post_orden(canal_venta=Orden.CANAL_PEDIDOS_YA)
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento_promocion, Decimal("2000.00"))
        self.assertEqual(orden.descuento, Decimal("0.00"))
        self.assertEqual(orden.monto_total, Decimal("7000.00"))

    def test_promo_canal_mas_descuento_manual_clampado(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("10000.00"),
            tipo_promocion="DESCUENTO_PCT",
            valor_promocion=Decimal("50.00"),
        )

        resp = self.post_orden(
            canal_venta=Orden.CANAL_UBER_EATS, descuento="99000.00"
        )
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento_promocion, Decimal("5000.00"))
        # El descuento manual se clampa al remanente tras aplicar la promoción.
        self.assertEqual(orden.descuento, Decimal("5000.00"))
        self.assertEqual(orden.monto_total, Decimal("0.00"))
        self.assertEqual(orden.calcular_total(), Decimal("0.00"))
        self.assertEqual(resp.json()["descuento_manual"], "5000.00")
        self.assertEqual(resp.json()["descuento_promocion"], "5000.00")
        self.assertEqual(resp.json()["descuento_total"], "10000.00")

    def test_sin_tier_usa_precio_base_y_descuento_manual_decimal(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_LOCAL, descuento="1234.56")
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento, Decimal("1234.56"))
        self.assertEqual(orden.descuento_promocion, Decimal("0.00"))
        self.assertEqual(orden.monto_total, Decimal("5765.44"))

    def test_descuento_json_float_aceptado_y_persistido(self):
        """[P2] Un número JSON float real se acepta y se guarda con precisión Decimal."""
        resp = self.post_orden(canal_venta=Orden.CANAL_LOCAL, descuento=1000.5)
        self.assertIn(resp.status_code, (200, 201), resp.content)

        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento, Decimal("1000.50"))
        self.assertEqual(orden.monto_total, Decimal("5999.50"))

    def test_descuento_booleano_devuelve_400(self):
        """[P2] `true` no debe interpretarse como descuento 1."""
        resp = self.post_orden(canal_venta=Orden.CANAL_LOCAL, descuento=True)
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_delivery_ignora_mesa_id_obsoleta(self):
        """[P2] Un canal de delivery nunca ocupa una mesa de salón."""
        from Menu.models import Area, Mesa

        area = Area.all_objects.create(restaurante=self.tenant, nombre="Salón")
        mesa = Mesa.all_objects.create(
            restaurante=self.tenant, area=area, numero="1"
        )

        resp = self.post_orden(
            canal_venta=Orden.CANAL_UBER_EATS, mesa_id=mesa.id, tipo_servicio="salon"
        )
        self.assertEqual(resp.status_code, 201, resp.content)

        orden = self.orden_creada(resp)
        self.assertIsNone(orden.mesa)
        self.assertIsNone(orden.mesa_id)
        self.assertEqual(orden.tipo_servicio, "delivery")


class ConfirmarOrdenPromocionTests(ManualDeliveryBaseTestCase):
    """[P0] El checkout del KDS no debe borrar el descuento por promoción de canal."""

    def setUp(self):
        super().setUp()
        self.insumo = Insumo.objects.create(
            restaurante=self.tenant,
            nombre="Carne Promo",
            stock_actual=Decimal("10.00"),
            stock_minimo=Decimal("1.00"),
            unidad_medida="unidad",
            costo_unitario=Decimal("1000.00"),
        )
        RecetaItem.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            insumo=self.insumo,
            cantidad=Decimal("1.00"),
        )
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Menu 1 Promo", precio_menus=Decimal("7000.00")
        )
        self.menu.platos.add(self.plato)
        MenuPrecioCanal.all_objects.create(
            restaurante=self.tenant,
            menu=self.menu,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("8990.00"),
            tipo_promocion="2X1",
        )

    def test_confirmar_orden_con_descuento_cero_preserva_promocion(self):
        resp = self.post_orden(
            canal_venta=Orden.CANAL_UBER_EATS,
            items=[{"tipo": "menu", "id": self.menu.id, "cantidad": 2}],
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento_promocion, Decimal("8990.00"))
        self.assertEqual(orden.monto_total, Decimal("8990.00"))

        # Payload exacto enviado por inicio.html: descuento 0 y tipo_pago Efectivo.
        confirm = self.client.post(
            f"/r/{self.tenant.slug}/pedidos/{orden.id}/confirmar/",
            data=json.dumps({"descuento": 0, "tipo_pago": "Efectivo"}),
            content_type="application/json",
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)

        orden.refresh_from_db()
        self.assertEqual(orden.descuento_promocion, Decimal("8990.00"))
        self.assertEqual(orden.descuento, Decimal("0.00"))
        self.assertEqual(orden.monto_total, Decimal("8990.00"))
        self.assertEqual(orden.calcular_total(), Decimal("8990.00"))
        self.assertEqual(orden.tipo_pago, "Delivery")
        self.assertEqual(self.turno.calcular_ventas_efectivo(), Decimal("0.00"))

        self.insumo.refresh_from_db()
        self.assertEqual(self.insumo.stock_actual, Decimal("8.00"))

    def test_confirmar_orden_manual_mas_promocion_mantiene_total(self):
        resp = self.post_orden(
            canal_venta=Orden.CANAL_UBER_EATS,
            descuento="1000.00",
            items=[{"tipo": "menu", "id": self.menu.id, "cantidad": 2}],
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        orden = self.orden_creada(resp)
        self.assertEqual(orden.descuento, Decimal("1000.00"))
        self.assertEqual(orden.descuento_promocion, Decimal("8990.00"))
        self.assertEqual(orden.monto_total, Decimal("7990.00"))

        confirm = self.client.post(
            f"/r/{self.tenant.slug}/pedidos/{orden.id}/confirmar/",
            data=json.dumps({"descuento": 1000}),
            content_type="application/json",
        )
        self.assertEqual(confirm.status_code, 200, confirm.content)

        orden.refresh_from_db()
        self.assertEqual(orden.descuento, Decimal("1000.00"))
        self.assertEqual(orden.descuento_promocion, Decimal("8990.00"))
        self.assertEqual(orden.monto_total, Decimal("7990.00"))
        self.assertEqual(orden.calcular_total(), Decimal("7990.00"))


class ModuloDeliveryApagadoTests(ManualDeliveryBaseTestCase):
    def setUp(self):
        super().setUp()
        self.tenant.modulo_delivery = False
        self.tenant.save(update_fields=["modulo_delivery"])

    def test_cajero_no_puede_crear_ubereats(self):
        resp = self.post_orden(canal_venta=Orden.CANAL_UBER_EATS)
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json()["modulo"], "delivery")
        self.assertFalse(
            Orden.all_objects.filter(
                restaurante=self.tenant, canal_venta=Orden.CANAL_UBER_EATS
            ).exists()
        )

    def test_pos_get_oculta_canales_de_delivery(self):
        resp = self.client.get(f"/r/{self.tenant.slug}/pedidos/crear/")
        self.assertEqual(resp.status_code, 200)
        canales = {c[0] for c in resp.context["canales_ventas"]}
        self.assertNotIn(Orden.CANAL_UBER_EATS, canales)
        self.assertNotIn(Orden.CANAL_PEDIDOS_YA, canales)
        self.assertNotIn(Orden.CANAL_DELIVERY, canales)
        self.assertEqual(resp.context["precios_canales_json"], {"plato": {}, "menu": {}})


class PosGetCanalesTests(ManualDeliveryBaseTestCase):
    def test_pos_get_cajero_expone_canales_delivery_y_precios(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("8990.00"),
            tipo_promocion="2X1",
        )

        resp = self.client.get(f"/r/{self.tenant.slug}/pedidos/crear/")
        self.assertEqual(resp.status_code, 200)

        canales = {c[0] for c in resp.context["canales_ventas"]}
        self.assertIn(Orden.CANAL_UBER_EATS, canales)
        self.assertIn(Orden.CANAL_PEDIDOS_YA, canales)
        self.assertIn(Orden.CANAL_DELIVERY, canales)

        precios = resp.context["precios_canales_json"]
        self.assertEqual(precios["plato"][str(self.plato.id)]["UberEats"]["precio"], "8990.00")
        self.assertEqual(
            precios["plato"][str(self.plato.id)]["UberEats"]["etiqueta_promocion"], "2x1"
        )


class PriceTierAPIsTests(ManualDeliveryBaseTestCase):
    def setUp(self):
        super().setUp()
        self.client.logout()
        self.client.login(username="delivery_admin", password="password123")
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Menu Tiers", precio_menus=Decimal("10990.00")
        )

    def _get(self, path):
        return self.client.get(f"/r/{self.tenant.slug}/{path}")

    def _post(self, path, payload):
        return self.client.post(
            f"/r/{self.tenant.slug}/{path}",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_obtener_tiers_plato_incluye_promociones(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("8990.00"),
            tipo_promocion="2X1",
        )

        resp = self._get(f"plato/{self.plato.id}/price-tiers/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("promo_choices", data)
        tier = next(t for t in data["tiers"] if t["canal"] == Orden.CANAL_UBER_EATS)
        self.assertEqual(tier["precio"], "8990.00")
        self.assertEqual(tier["tipo_promocion"], "2X1")
        self.assertEqual(tier["etiqueta_promocion"], "2x1")
        self.assertIsNone(tier["valor_promocion"])

    def test_guardar_price_tier_plato_promo_2x1(self):
        resp = self._post(
            f"plato/{self.plato.id}/price-tiers/guardar/",
            {"canal": Orden.CANAL_UBER_EATS, "precio": "8990.50", "tipo_promocion": "2X1"},
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        tier = PlatoPrecioCanal.objects.get(
            restaurante=self.tenant, plato=self.plato, canal=Orden.CANAL_UBER_EATS
        )
        self.assertIsInstance(tier.precio, Decimal)
        self.assertEqual(tier.precio, Decimal("8990.50"))
        self.assertEqual(tier.tipo_promocion, "2X1")

    def test_guardar_price_tier_plato_devuelve_400_promo_invalida(self):
        resp = self._post(
            f"plato/{self.plato.id}/price-tiers/guardar/",
            {
                "canal": Orden.CANAL_UBER_EATS,
                "precio": "8990",
                "tipo_promocion": "DESCUENTO_PCT",
                "valor_promocion": "150",
            },
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(
            PlatoPrecioCanal.objects.filter(
                restaurante=self.tenant, plato=self.plato, canal=Orden.CANAL_UBER_EATS
            ).exists()
        )

    def test_guardar_price_tier_plato_devuelve_400_precio_invalido(self):
        resp = self._post(
            f"plato/{self.plato.id}/price-tiers/guardar/",
            {"canal": Orden.CANAL_UBER_EATS, "precio": "0"},
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_obtener_tiers_menu_incluye_promociones(self):
        MenuPrecioCanal.all_objects.create(
            restaurante=self.tenant,
            menu=self.menu,
            canal=Orden.CANAL_PEDIDOS_YA,
            precio=Decimal("9990.00"),
            tipo_promocion="DESCUENTO_PCT",
            valor_promocion=Decimal("10.00"),
        )

        resp = self._get(f"menu/{self.menu.id}/price-tiers/")
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["menu"]["precio_base"], "10990.00")
        self.assertIn("promo_choices", data)

        tier = next(t for t in data["tiers"] if t["canal"] == Orden.CANAL_PEDIDOS_YA)
        self.assertEqual(tier["precio"], "9990.00")
        self.assertEqual(tier["tipo_promocion"], "DESCUENTO_PCT")
        self.assertEqual(tier["valor_promocion"], "10.00")
        self.assertEqual(tier["etiqueta_promocion"], "-10%")

        fallback = next(t for t in data["tiers"] if t["canal"] == Orden.CANAL_LOCAL)
        self.assertEqual(fallback["precio"], "10990.00")
        self.assertEqual(fallback["sku_externo"], f"SKU-MENU-{self.menu.id}-LOCAL")

    def test_guardar_price_tier_menu_precio_promo(self):
        resp = self._post(
            f"menu/{self.menu.id}/price-tiers/guardar/",
            {
                "canal": Orden.CANAL_UBER_EATS,
                "precio": "12990.00",
                "tipo_promocion": "PRECIO_PROMO",
                "valor_promocion": "9990.00",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        tier = MenuPrecioCanal.all_objects.get(
            restaurante=self.tenant, menu=self.menu, canal=Orden.CANAL_UBER_EATS
        )
        self.assertIsInstance(tier.precio, Decimal)
        self.assertEqual(tier.precio, Decimal("12990.00"))
        self.assertEqual(tier.valor_promocion, Decimal("9990.00"))

    def test_guardar_price_tier_menu_devuelve_400_promo_invalida(self):
        resp = self._post(
            f"menu/{self.menu.id}/price-tiers/guardar/",
            {
                "canal": Orden.CANAL_UBER_EATS,
                "precio": "12990",
                "tipo_promocion": "PRECIO_PROMO",
                "valor_promocion": "13990",
            },
        )
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_obtener_tiers_plato_cross_tenant_404(self):
        resp = self._get(f"plato/{self.plato_otro.id}/price-tiers/")
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_obtener_tiers_menu_cross_tenant_404(self):
        resp = self._get(f"menu/{self.menu_otro.id}/price-tiers/")
        self.assertEqual(resp.status_code, 404, resp.content)

    def test_guardar_tier_menu_cross_tenant_404(self):
        resp = self._post(
            f"menu/{self.menu_otro.id}/price-tiers/guardar/",
            {"canal": Orden.CANAL_UBER_EATS, "precio": "9990.00"},
        )
        self.assertEqual(resp.status_code, 404, resp.content)


class PosTemplatePreciosCanalTests(ManualDeliveryBaseTestCase):
    """Fase 3 (UI): el POS expone los price tiers por canal y el bloqueo de caja."""

    def setUp(self):
        super().setUp()
        self.categoria = Categoria.objects.create(
            restaurante=self.tenant, nombre="Churrascos", orden=0
        )
        self.plato.categoria = self.categoria
        self.plato.save(update_fields=["categoria"])

        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant,
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            precio=Decimal("8990.00"),
            tipo_promocion="2X1",
        )
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Combo Promo", precio_menus=Decimal("9990.00")
        )
        MenuPrecioCanal.all_objects.create(
            restaurante=self.tenant,
            menu=self.menu,
            canal=Orden.CANAL_PEDIDOS_YA,
            precio=Decimal("10990.00"),
            tipo_promocion="DESCUENTO_PCT",
            valor_promocion=Decimal("20.00"),
        )

    def _get_pos(self):
        resp = self.client.get(f"/r/{self.tenant.slug}/pedidos/crear/")
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_pos_embebe_json_de_precios_por_canal(self):
        resp = self._get_pos()
        self.assertContains(resp, 'id="precios-canales-data"')

        html = resp.content.decode("utf-8")
        match = re.search(
            r'<script id="precios-canales-data" type="application/json">(.*?)</script>',
            html,
            re.S,
        )
        self.assertIsNotNone(match, "Falta el json_script de precios por canal")

        data = json.loads(match.group(1))
        self.assertIn("plato", data)
        self.assertIn("menu", data)

        tier_plato = data["plato"][str(self.plato.id)]["UberEats"]
        self.assertEqual(tier_plato["precio"], "8990.00")
        self.assertEqual(tier_plato["tipo_promocion"], "2X1")
        self.assertEqual(tier_plato["etiqueta_promocion"], "2x1")

        tier_menu = data["menu"][str(self.menu.id)]["PedidosYa"]
        self.assertEqual(tier_menu["precio"], "10990.00")
        self.assertEqual(tier_menu["tipo_promocion"], "DESCUENTO_PCT")
        self.assertEqual(tier_menu["etiqueta_promocion"], "-20%")

    def test_pos_expone_controles_de_canal_promo_y_bloqueo_de_caja(self):
        resp = self._get_pos()
        self.assertContains(resp, 'id="hint-pago-plataforma"')
        self.assertContains(resp, 'id="row-promo-canal"')
        self.assertContains(resp, 'id="resumen-promo-canal"')

        for canal in (Orden.CANAL_UBER_EATS, Orden.CANAL_PEDIDOS_YA, Orden.CANAL_DELIVERY):
            self.assertContains(resp, f'<option value="{canal}">')

        self.assertContains(resp, 'class="js-card-precio')
        self.assertContains(resp, 'class="js-card-promo-badge"')
        self.assertContains(resp, 'class="js-card-unavail-badge"')
        self.assertContains(resp, 'data-precio-base="7000.00"')

    def test_pos_sin_modulo_delivery_no_expone_plataformas(self):
        self.tenant.modulo_delivery = False
        self.tenant.save(update_fields=["modulo_delivery"])

        resp = self._get_pos()
        self.assertNotContains(resp, f'<option value="{Orden.CANAL_UBER_EATS}">')
        self.assertNotContains(resp, f'<option value="{Orden.CANAL_PEDIDOS_YA}">')


class CrudTemplatePriceTiersTests(ManualDeliveryBaseTestCase):
    """Fase 3 (UI): modal unificado de precios/promos para platos y menús."""

    def setUp(self):
        super().setUp()
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Menu CRUD", precio_menus=Decimal("10990.00")
        )
        self.client.logout()
        self.client.login(username="delivery_admin", password="password123")

    def _get_crud(self):
        resp = self.client.get(f"/r/{self.tenant.slug}/crud/")
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_crud_muestra_triggers_de_precios_para_plato_y_menu(self):
        resp = self._get_crud()
        self.assertContains(resp, 'data-entity="plato"')
        self.assertContains(resp, 'data-entity="menu"')
        self.assertContains(resp, "Precios Delivery")
        self.assertContains(resp, 'id="modal-price-tiers"')

    def test_crud_modal_incluye_controles_de_promocion(self):
        resp = self._get_crud()
        html = resp.content.decode("utf-8")

        # Los controles por canal (select de promoción y valor) se construyen por JS.
        self.assertIn("tier-promo-", html)
        self.assertIn("tier-valor-promo-", html)
        for promo in ("NINGUNA", "2X1", "DESCUENTO_PCT", "PRECIO_PROMO"):
            self.assertIn(promo, html)
        self.assertIn("Precios y Promos Delivery", html)

    def test_crud_sin_modulo_delivery_oculta_precios_por_canal(self):
        self.tenant.modulo_delivery = False
        self.tenant.save(update_fields=["modulo_delivery"])

        resp = self._get_crud()
        self.assertNotContains(resp, 'data-entity="menu"')
        self.assertNotContains(resp, 'data-entity="plato"')
        self.assertNotContains(resp, 'id="modal-price-tiers"')

    # -------------------------------------- layout del modal (sin recorte visual)

    def _bloque_modal_tiers(self, html):
        """Devuelve el HTML comprendido entre `#modal-price-tiers` y el cierre del contenedor."""
        inicio = html.index('id="modal-price-tiers"')
        fin = html.index("MODAL CREAR / EDITAR PLATO", inicio)
        return html[inicio:fin]

    def test_modal_tiers_tabla_scrollea_en_horizontal(self):
        """Regresion: la tabla de 7 columnas se recortaba y ocultaba el boton Guardar."""
        html = self._get_crud().content.decode("utf-8")
        bloque = self._bloque_modal_tiers(html)

        # El wrapper de la tabla es el div inmediatamente anterior al <table>.
        antes_de_tabla = bloque[:bloque.index("<table")]
        wrapper = antes_de_tabla[antes_de_tabla.rindex("<div"):]

        self.assertIn("overflow-x-auto", wrapper, "El wrapper de la tabla debe scrollear, no recortar")
        self.assertNotIn("overflow-hidden", wrapper)

    def test_modal_tiers_no_esta_limitado_a_max_w_2xl(self):
        html = self._get_crud().content.decode("utf-8")
        bloque = self._bloque_modal_tiers(html)
        primera_linea = bloque[:bloque.index("<!-- Cabecera")]

        self.assertNotIn("max-w-2xl", primera_linea)
        self.assertIn("max-w-7xl", primera_linea)
        self.assertIn('style="max-width: 66rem;"', primera_linea)

    def test_modal_tiers_sku_usa_ancho_compilado(self):
        """`w-32` no existe en app.v2.min.css: el input se desbordaba con su ancho intrinseco."""
        html = self._get_crud().content.decode("utf-8")
        self.assertNotIn("w-32", html)
        self.assertIn("tier-sku-", html)

    def test_boton_guardar_todos_tiers_se_renderiza(self):
        html = self._get_crud().content.decode("utf-8")
        self.assertIn('id="btn-guardar-todos-tiers"', html)

        # Copia del footer: ancla + cierre del contenedor de botones.
        footer = html[html.index('id="btn-cerrar-tiers-footer"'):]
        footer = footer[:footer.index("<!-- ==================== MODAL CREAR")]
        self.assertIn('id="btn-guardar-todos-tiers"', footer)
        self.assertIn("Guardar todos", footer)

    def test_boton_guardar_todos_tiers_omitido_sin_modulo_delivery(self):
        self.tenant.modulo_delivery = False
        self.tenant.save(update_fields=["modulo_delivery"])

        resp = self._get_crud()
        self.assertNotContains(resp, 'id="btn-guardar-todos-tiers"')
        self.assertNotContains(resp, 'id="btn-cerrar-tiers-footer"')

    def test_utilidades_tailwind_del_modal_estan_compiladas(self):
        """Cada clase de layout usada en el modal debe existir en el CSS compilado."""
        css_path = Path(__file__).resolve().parents[1] / "static" / "Menu" / "css" / "app.v2.min.css"
        css = css_path.read_text(encoding="utf-8")

        html = self._get_crud().content.decode("utf-8")
        bloque = self._bloque_modal_tiers(html)

        requeridas = [
            "max-w-7xl", "overflow-x-auto", "whitespace-nowrap", "justify-end",
            "items-center", "gap-2", "gap-1", "px-4", "py-2", "px-2", "py-3",
            "rounded-xl", "font-bold", "text-xs", "transition", "inline-flex",
            "shadow-sm", "border-collapse",
        ]
        for clase in requeridas:
            with self.subTest(clase=clase):
                self.assertIn(clase, bloque, f"La clase {clase} no se usa en el modal renderizado")
                self.assertIn(f".{clase}", css, f"La clase {clase} no esta compilada en app.v2.min.css")

        # Utilidades con caracteres escapados por Tailwind: hover:, slash, brackets.
        escapadas = {
            "hover:bg-emerald-700": ".hover\\:bg-emerald-700:",
            "bg-slate-100/70": ".bg-slate-100\\/70{",
            "max-h-[90vh]": ".max-h-\\[90vh\\]{",
        }
        for clase, selector in escapadas.items():
            with self.subTest(clase=clase):
                self.assertIn(clase, bloque, f"La clase {clase} no se usa en el modal renderizado")
                self.assertIn(
                    selector, css, f"La clase {clase} no esta compilada en app.v2.min.css"
                )


class PlantillasSinEfectosCostososTests(TestCase):
    """Higiene visual: cero backdrop-blur y cero animate-pulse en las plantillas de Fase 3."""

    def test_plantillas_pos_y_crud_sin_backdrop_blur_ni_animate_pulse(self):
        from pathlib import Path

        base = Path(__file__).resolve().parents[1] / "templates" / "Menu"
        for nombre in ("pedidos_crear.html", "crud.html"):
            texto = (base / nombre).read_text(encoding="utf-8")
            with self.subTest(plantilla=nombre):
                self.assertNotIn("backdrop-blur", texto)
                self.assertNotIn("animate-pulse", texto)


class PromoJavaScriptContratoTests(TestCase):
    """El JS del POS replica el cálculo Decimal del backend (contrato de promociones)."""

    def test_pedidos_crear_incluye_calculo_de_promociones_equivalente(self):
        from pathlib import Path

        base = Path(__file__).resolve().parents[1] / "templates" / "Menu"
        texto = (base / "pedidos_crear.html").read_text(encoding="utf-8")
        self.assertIn("function calcularDescuentoPromoItem", texto)
        self.assertIn("function obtenerPrecioYPromo", texto)
        self.assertIn("function obtenerTierItem", texto)
        self.assertIn("function aplicarCanalSeleccionado", texto)
        # Sin sintaxis moderna incompatible con Opera antiguo en el código nuevo.
        self.assertNotIn("PRECIOS_CANALES?.", texto)



class CrudTemplateModulosApagadosTests(ManualDeliveryBaseTestCase):
    """Regresion: `/crud/` no debe romper su JS cuando hay modulos opcionales apagados.

    Bug original: con ``modulo_delivery=False`` el modal de price tiers no se
    renderiza, pero el bloque ``1.1`` del ``DOMContentLoaded`` hacia
    ``tiersTbody.addEventListener(...)`` sobre ``null``. Ese ``TypeError`` abortaba
    el callback y dejaba sin listener a ``#btn-crear-plato``, ``.btn-editar-plato``
    y ``#btn-crear-menu``: la pantalla de Edicion quedaba "muerta" salvo el modal
    de Receta/Insumos que se enganchaba antes del crash.
    """

    HARNESS = Path(__file__).resolve().parent / "js" / "crud_domcontentloaded_harness.js"

    def setUp(self):
        super().setUp()
        self.categoria = Categoria.objects.create(
            restaurante=self.tenant, nombre="Fondos", orden=0
        )
        self.plato.categoria = self.categoria
        self.plato.save(update_fields=["categoria"])
        self.menu = MenuCombo.objects.create(
            restaurante=self.tenant, nombre="Combo Base", precio_menus=Decimal("8990.00")
        )
        Insumo.objects.create(
            restaurante=self.tenant,
            codigo="INS-HARINA",
            nombre="Harina",
            unidad_medida=Insumo.UNIDAD_KG,
            stock_actual=Decimal("10.000"),
        )
        self.client.logout()
        self.client.login(username="delivery_admin", password="password123")
        # Rebinda la sesion de caja del tenant (el login la reinicia) para que el
        # POS acepte como cajero del restaurante activo.
        self.activar_sesion(self.tenant)

    # ------------------------------------------------------------------ helpers

    def _configurar_modulos(self, delivery, inventario, salones):
        self.tenant.modulo_delivery = delivery
        self.tenant.modulo_inventario = inventario
        self.tenant.modulo_salones_mesas = salones
        self.tenant.save(update_fields=[
            "modulo_delivery", "modulo_inventario", "modulo_salones_mesas",
        ])

    def _render_crud(self, tab=None):
        url = f"/r/{self.tenant.slug}/crud/"
        if tab:
            url += f"?tab={tab}"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode("utf-8")

    @staticmethod
    def _sanitizar_template(crudo):
        """Reemplaza los tags de Django por literales JS validos (no borra el nodo).

        Este test ejecuta el JS, no solo lo compara: por eso `{{ x }}` no puede
        quedar vacio dentro de una expresion (`const X = ;` no es JS valido).
        """
        texto = re.sub(r"\{%\s*csrf_token\s*%\}", "", crudo)
        # if/else/endif -> literal string (sirve para asignaciones y para URLs).
        texto = re.sub(
            r"\{%\s*if\s+[^%]*%\}.*?\{%\s*endif\s*%\}",
            "/stub-value/",
            texto,
            flags=re.S,
        )
        texto = re.sub(r"\{%\s*url\s+[^%]*%\}", "/stub-url/", texto)
        # `modulos.x|yesno:"true,false"` debe seguir siendo boolean.
        texto = re.sub(
            r"\{\{\s*[\w.]+\|yesno:[^}]*\}\}",
            "true",
            texto,
        )
        # Cualquier otro `{{ var }}` se vuelve literal string.
        texto = re.sub(r"\{\{.*?\}\}", "/stub-value/", texto)
        return texto

    @classmethod
    def _extraer_scripts(cls, html):
        """Devuelve los bloques `<script>` inline (sin tags de Django), como los ve el navegador."""
        bloques = []
        for apertura, crudo in re.findall(
            r"<script((?:\s[^>]*)?)>(.*?)</script>", html, re.S
        ):
            atributos = apertura.lower()
            # `json_script` y otros bloques de datos no son JS ejecutable.
            if "type=" in atributos and "javascript" not in atributos:
                continue
            if "src=" in atributos:
                continue
            if "<script" in crudo:
                continue
            texto = cls._sanitizar_template(crudo)
            if texto.strip():
                bloques.append(texto)
        return bloques

    def _ids_requeridos(self, delivery, inventario, salones, tab):
        """Ids que DEBEN tener listener tras DOMContentLoaded segun el HTML renderizado."""
        requeridos = []
        if tab != "mesas":
            if "id=\"btn-crear-plato\"" in self.html_actual:
                requeridos.append("btn-crear-plato")
            if "id=\"btn-crear-menu\"" in self.html_actual:
                requeridos.append("btn-crear-menu")
            if "id=\"cerrar-modal-plato\"" in self.html_actual:
                requeridos.append("cerrar-modal-plato")
            if "id=\"cerrar-modal-menu\"" in self.html_actual:
                requeridos.append("cerrar-modal-menu")
        if inventario and tab != "mesas":
            if "id=\"btn-cerrar-receta\"" in self.html_actual:
                requeridos.append("btn-cerrar-receta")
        if delivery and tab != "mesas":
            if "id=\"btn-cerrar-tiers\"" in self.html_actual:
                requeridos.append("btn-cerrar-tiers")
            if "id=\"btn-guardar-todos-tiers\"" in self.html_actual:
                requeridos.append("btn-guardar-todos-tiers")
        if salones and tab == "mesas":
            for _id in ("btn-crear-salon", "btn-crear-mesa", "cerrar-modal-salon", "cerrar-modal-mesa"):
                if f'id="{_id}"' in self.html_actual:
                    requeridos.append(_id)
        return list(dict.fromkeys(requeridos))

    def _ejecutar_domcontentloaded(self, tab=None):
        """Corre el harness de Node sobre el HTML renderizado. Devuelve el resultado."""
        self.html_actual = self._render_crud(tab=tab)
        scripts = self._extraer_scripts(self.html_actual)
        self.assertTrue(scripts, "No se extrayeron bloques <script> del crud renderizado")

        # Verificacion pura de sintaxis y de sintaxis insegura, sin depender de node.
        for codigo in scripts:
            with self.subTest(chequeo="sintaxis-opera"):
                self.assertNotIn("?.", codigo, "Optional chaining no soportado por Opera antiguo")
                self.assertNotIn("??", codigo, "Nullish coalescing no soportado por Opera antiguo")

        if not shutil.which("node"):
            self.skipTest("node no esta en PATH: se omite la ejecucion del DOM simulado")

        requeridos = self._ids_requeridos(
            self.tenant.modulo_delivery,
            self.tenant.modulo_inventario,
            self.tenant.modulo_salones_mesas,
            tab or "carta",
        )

        with tempfile.TemporaryDirectory() as tmp:
            payload_path = Path(tmp) / "payload.json"
            payload_path.write_text(
                json.dumps({"html": self.html_actual, "scripts": scripts, "required_ids": requeridos}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(self.HARNESS), str(payload_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, f"Harness fallo: {proc.stderr[:2000]}")

        resultado = json.loads(proc.stdout)
        self.assertEqual(resultado["errores"], [], "DOMContentLoaded lanzo errores en runtime")
        self.assertEqual(
            resultado["faltantes"], [],
            f"Listeners no enganchados tras DOMContentLoaded: {resultado['faltantes']}",
        )
        return resultado

    # -------------------------------------------------------------------- tests

    def test_crud_sin_delivery_con_inventario_no_rompe_el_js(self):
        """Escenario exacto de produccion: delivery apagado, inventario encendido."""
        self._configurar_modulos(delivery=False, inventario=True, salones=True)

        resultado = self._ejecutar_domcontentloaded()

        self.assertIn("btn-crear-plato", resultado["attached"])
        self.assertIn("btn-crear-menu", resultado["attached"])
        self.assertIn("btn-cerrar-receta", resultado["attached"])
        self.assertNotIn("btn-cerrar-tiers", resultado["attached"])
        self.assertNotIn("btn-guardar-todos-tiers", resultado["attached"])

    def test_crud_con_delivery_sin_inventario_no_rompe_el_js(self):
        self._configurar_modulos(delivery=True, inventario=False, salones=True)

        resultado = self._ejecutar_domcontentloaded()

        self.assertIn("btn-crear-plato", resultado["attached"])
        self.assertIn("btn-crear-menu", resultado["attached"])
        self.assertIn("btn-cerrar-tiers", resultado["attached"])
        self.assertIn("btn-guardar-todos-tiers", resultado["attached"])
        self.assertNotIn("btn-cerrar-receta", resultado["attached"])

    def test_crud_todos_los_modulos_opcionales_apagados(self):
        self._configurar_modulos(delivery=False, inventario=False, salones=False)

        resultado = self._ejecutar_domcontentloaded()

        self.assertIn("btn-crear-plato", resultado["attached"])
        self.assertIn("btn-crear-menu", resultado["attached"])

    def test_crud_todos_los_modulos_encendidos_pestana_carta(self):
        self._configurar_modulos(delivery=True, inventario=True, salones=True)

        resultado = self._ejecutar_domcontentloaded(tab=None)

        for _id in ("btn-crear-plato", "btn-crear-menu", "btn-cerrar-receta", "btn-cerrar-tiers",
                    "btn-guardar-todos-tiers"):
            self.assertIn(_id, resultado["attached"])

    def test_crud_todos_los_modulos_encendidos_pestana_mesas(self):
        self._configurar_modulos(delivery=True, inventario=True, salones=True)

        resultado = self._ejecutar_domcontentloaded(tab="mesas")

        # En ?tab=mesas el catalogo no se renderiza: los modales de plato/menu no existen.
        self.assertNotIn("btn-crear-plato", resultado["attached"])
        self.assertIn("btn-crear-salon", resultado["attached"])
        self.assertIn("btn-crear-mesa", resultado["attached"])

    def test_crud_sin_salones_mesas_con_tab_mesas_cae_a_carta(self):
        """`?tab=mesas` se degrada a 'carta' si el modulo de salones esta apagado."""
        self._configurar_modulos(delivery=True, inventario=True, salones=False)

        resultado = self._ejecutar_domcontentloaded(tab="mesas")

        self.assertIn("btn-crear-plato", resultado["attached"])
        self.assertNotIn("btn-crear-salon", resultado["attached"])

    def test_crud_pedidos_crear_sin_modulos_opcionales_no_rompe_el_js(self):
        """`pedidos_crear.html` tambien debe ejecutar DOMContentLoaded sin errores."""
        self._configurar_modulos(delivery=False, inventario=False, salones=False)

        resp = self.client.get(f"/r/{self.tenant.slug}/pedidos/crear/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        scripts = self._extraer_scripts(html)
        self.assertTrue(scripts, "No se extrayeron bloques <script> de pedidos_crear")

        for codigo in scripts:
            with self.subTest(chequeo="sintaxis-opera"):
                self.assertNotIn("?.", codigo)
                self.assertNotIn("??", codigo)

        if not shutil.which("node"):
            self.skipTest("node no esta en PATH: se omite la ejecucion del DOM simulado")

        with tempfile.TemporaryDirectory() as tmp:
            payload_path = Path(tmp) / "payload.json"
            payload_path.write_text(
                json.dumps({"html": html, "scripts": scripts, "required_ids": []}),
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(self.HARNESS), str(payload_path)],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(proc.returncode, 0, f"Harness fallo: {proc.stderr[:2000]}")
        resultado = json.loads(proc.stdout)
        self.assertEqual(resultado["errores"], [], "pedidos_crear.html lanzo errores en runtime")
