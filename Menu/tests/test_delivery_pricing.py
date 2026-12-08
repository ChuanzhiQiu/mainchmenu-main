"""
TDD: Price tiers de Menú por canal, promociones por canal y motor de precios Decimal.

Cubre:
1. ``MenuPrecioCanal``: creación, validación cross-tenant, ``unique_together`` y
   aislamiento estricto de ``TenantManager`` entre tenants.
2. Validación de promociones en ``PlatoPrecioCanal`` y ``MenuPrecioCanal``.
3. ``Menu.get_precio_para_canal`` y ``OrdenItem.save()`` usando el tier del canal.
4. Motor ``calcular_descuento_promocion`` (2X1, % y precio promocional) sin drift.
5. ``serializar_precios_canales_pos``: 2 queries y aislamiento por tenant.
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from Menu.models import (
    Menu as MenuCombo,
    MenuPrecioCanal,
    Orden,
    OrdenItem,
    Plato,
    PlatoPrecioCanal,
    Restaurante,
)
from Menu.services.pricing_service import (
    calcular_descuento_promocion,
    etiqueta_promocion,
    resolver_precio_y_promo_item,
    serializar_precios_canales_pos,
    validar_promocion_campos,
)
from Menu.tenant_context import (

    reset_current_tenant,
    set_current_tenant,
)


class DeliveryPricingBaseTestCase(TestCase):
    """Base con dos tenants y un plato/menú por tenant."""

    def setUp(self):
        self._tenant_tokens = []
        self._set_tenant(None)

        self.tenant_a = Restaurante.objects.create(
            nombre="Mainch Central Delivery",
            slug="mainch-central-delivery",
            activo=True,
        )
        self.tenant_b = Restaurante.objects.create(
            nombre="Smash Express Delivery",
            slug="smash-express-delivery",
            activo=True,
        )

        self.plato_a = Plato.all_objects.create(
            restaurante=self.tenant_a, nombre="Churrasco Italiano", valor=Decimal("8990.00")
        )
        self.plato_a_2 = Plato.all_objects.create(
            restaurante=self.tenant_a, nombre="Papas Fritas", valor=Decimal("2990.00")
        )
        self.menu_a = MenuCombo.all_objects.create(
            restaurante=self.tenant_a, nombre="Combo Italiano", precio_menus=Decimal("10990.00")
        )
        self.menu_a.platos.add(self.plato_a, self.plato_a_2)

        self.plato_b = Plato.all_objects.create(
            restaurante=self.tenant_b, nombre="Hamburguesa Smash", valor=Decimal("6990.00")
        )
        self.menu_b = MenuCombo.all_objects.create(
            restaurante=self.tenant_b, nombre="Combo Smash", precio_menus=Decimal("8490.00")
        )
        self.menu_b.platos.add(self.plato_b)

    def tearDown(self):
        while self._tenant_tokens:
            reset_current_tenant(self._tenant_tokens.pop())

    def _set_tenant(self, tenant):
        self._tenant_tokens.append(set_current_tenant(tenant))

    def crear_tier_menu(self, **overrides):
        datos = {
            "restaurante": self.tenant_a,
            "menu": self.menu_a,
            "canal": "UberEats",
            "precio": Decimal("12490.00"),
        }
        datos.update(overrides)
        return MenuPrecioCanal.all_objects.create(**datos)


class MenuPrecioCanalModelTests(DeliveryPricingBaseTestCase):
    """Modelo ``MenuPrecioCanal``: creación, tenancy y unicidad por canal."""

    def test_creacion_basica_asigna_restaurante_desde_menu(self):
        tier = MenuPrecioCanal.objects.create(
            menu=self.menu_a,
            canal="UberEats",
            precio=Decimal("12490.00"),
            sku_externo="COMBO-UBER-01",
        )
        self.assertEqual(tier.restaurante_id, self.tenant_a.id)
        self.assertTrue(tier.disponible)
        self.assertEqual(tier.tipo_promocion, MenuPrecioCanal.PROMO_NINGUNA)
        self.assertIsNone(tier.valor_promocion)
        self.assertEqual(tier.sku_externo, "COMBO-UBER-01")

    def test_clean_rechaza_contaminacion_cross_tenant(self):
        tier = MenuPrecioCanal(
            restaurante=self.tenant_b,
            menu=self.menu_a,
            canal="UberEats",
            precio=Decimal("12490.00"),
        )
        with self.assertRaises(ValidationError):
            tier.full_clean()

    def test_save_rechaza_contaminacion_cross_tenant(self):
        tier = MenuPrecioCanal(
            restaurante=self.tenant_b,
            menu=self.menu_a,
            canal="UberEats",
            precio=Decimal("12490.00"),
        )
        with self.assertRaises(ValidationError):
            tier.save()

    def test_unique_together_menu_canal(self):
        self.crear_tier_menu()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.crear_tier_menu(precio=Decimal("9990.00"))

    def test_tenant_manager_aisla_tiers_entre_tenants(self):
        self.crear_tier_menu()
        MenuPrecioCanal.all_objects.create(
            restaurante=self.tenant_b,
            menu=self.menu_b,
            canal="UberEats",
            precio=Decimal("9990.00"),
        )

        self._set_tenant(self.tenant_a)
        canales_a = list(MenuPrecioCanal.objects.values_list("restaurante_id", flat=True))
        self.assertEqual(canales_a, [self.tenant_a.id])

        self._set_tenant(self.tenant_b)
        canales_b = list(MenuPrecioCanal.objects.values_list("restaurante_id", flat=True))
        self.assertEqual(canales_b, [self.tenant_b.id])

        self.assertEqual(MenuPrecioCanal.all_objects.count(), 2)

    def test_precio_negativo_rechazado(self):
        tier = MenuPrecioCanal(
            menu=self.menu_a, canal="Local", precio=Decimal("-1.00")
        )
        with self.assertRaises(ValidationError):
            tier.full_clean()


class PromocionesValidacionTests(DeliveryPricingBaseTestCase):
    """Validación de ``tipo_promocion`` / ``valor_promocion`` en ambos modelos."""

    def test_plato_2x1_normaliza_valor_a_none(self):
        tier = PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_a,
            canal="UberEats",
            precio=Decimal("8990.00"),
            tipo_promocion=PlatoPrecioCanal.PROMO_2X1,
            valor_promocion=Decimal("50.00"),
        )
        self.assertIsNone(tier.valor_promocion)

    def test_menu_2x1_normaliza_valor_a_none(self):
        tier = self.crear_tier_menu(
            tipo_promocion=MenuPrecioCanal.PROMO_2X1,
            valor_promocion=Decimal("30.00"),
        )
        self.assertIsNone(tier.valor_promocion)

    def test_descuento_pct_valido(self):
        tier = self.crear_tier_menu(
            tipo_promocion=MenuPrecioCanal.PROMO_DESCUENTO_PCT,
            valor_promocion=Decimal("15.00"),
        )
        self.assertEqual(tier.valor_promocion, Decimal("15.00"))

    def test_descuento_pct_cero_invalido(self):
        with self.assertRaises(ValidationError):
            self.crear_tier_menu(
                tipo_promocion=MenuPrecioCanal.PROMO_DESCUENTO_PCT,
                valor_promocion=Decimal("0.00"),
            )

    def test_descuento_pct_mayor_a_cien_invalido(self):
        with self.assertRaises(ValidationError):
            self.crear_tier_menu(
                tipo_promocion=MenuPrecioCanal.PROMO_DESCUENTO_PCT,
                valor_promocion=Decimal("101.00"),
            )

    def test_plato_descuento_pct_invalido(self):
        with self.assertRaises(ValidationError):
            PlatoPrecioCanal.objects.create(
                restaurante=self.tenant_a,
                plato=self.plato_a,
                canal="Local",
                precio=Decimal("8990.00"),
                tipo_promocion=PlatoPrecioCanal.PROMO_DESCUENTO_PCT,
                valor_promocion=Decimal("101.00"),
            )

    def test_precio_promocional_igual_o_mayor_al_precio_invalido(self):
        with self.assertRaises(ValidationError):
            self.crear_tier_menu(
                tipo_promocion=MenuPrecioCanal.PROMO_PRECIO_FIJO,
                valor_promocion=Decimal("12490.00"),
            )
        with self.assertRaises(ValidationError):
            self.crear_tier_menu(
                canal="Local",
                tipo_promocion=MenuPrecioCanal.PROMO_PRECIO_FIJO,
                valor_promocion=Decimal("12990.00"),
            )

    def test_precio_promocional_negativo_invalido(self):
        with self.assertRaises(ValidationError):
            self.crear_tier_menu(
                tipo_promocion=MenuPrecioCanal.PROMO_PRECIO_FIJO,
                valor_promocion=Decimal("-100.00"),
            )

    def test_precio_promocional_valido(self):
        tier = self.crear_tier_menu(
            tipo_promocion=MenuPrecioCanal.PROMO_PRECIO_FIJO,
            valor_promocion=Decimal("9990.00"),
        )
        self.assertEqual(tier.valor_promocion, Decimal("9990.00"))

    def test_validar_promocion_campos_estricto(self):
        self.assertIsNone(validar_promocion_campos(Decimal("8990.00"), "NINGUNA", "12"))
        self.assertEqual(
            validar_promocion_campos(Decimal("8990.00"), "DESCUENTO_PCT", "33.33"),
            Decimal("33.33"),
        )
        with self.assertRaises(ValueError):
            validar_promocion_campos(Decimal("8990.00"), "DESCUENTO_PCT", "0")
        with self.assertRaises(ValueError):
            validar_promocion_campos(Decimal("8990.00"), "PRECIO_PROMO", "8990.00")
        with self.assertRaises(ValueError):
            validar_promocion_campos(Decimal("8990.00"), "INEXISTENTE", "1")
        with self.assertRaises(ValueError):
            validar_promocion_campos(Decimal("8990.00"), "DESCUENTO_PCT", "")


class PrecioPorCanalOrdenTests(DeliveryPricingBaseTestCase):
    """``Menu.get_precio_para_canal`` y resolución de precio en ``OrdenItem``."""

    def test_get_precio_para_canal_usa_tier_y_fallback(self):
        self.crear_tier_menu(precio=Decimal("12490.00"))
        self.assertEqual(
            self.menu_a.get_precio_para_canal("UberEats"), Decimal("12490.00")
        )
        # Canal sin tier configurado -> precio base del combo.
        self.assertEqual(
            self.menu_a.get_precio_para_canal("Local"), Decimal("10990.00")
        )

    def test_get_precio_para_canal_ignora_tier_no_disponible(self):
        self.crear_tier_menu(precio=Decimal("12490.00"), disponible=False)
        self.assertEqual(
            self.menu_a.get_precio_para_canal("UberEats"), Decimal("10990.00")
        )

    def test_orden_item_usa_precio_de_menu_por_canal(self):
        self.crear_tier_menu(precio=Decimal("12490.00"))
        orden = Orden.objects.create(
            restaurante=self.tenant_a,
            cliente="Cliente Uber",
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        item = OrdenItem(orden=orden, menu=self.menu_a, cantidad=1)
        item.save()
        self.assertEqual(item.precio_unitario, Decimal("12490.00"))

    def test_orden_item_fallback_a_precio_menus(self):
        orden = Orden.objects.create(
            restaurante=self.tenant_a,
            cliente="Cliente Local",
            canal_venta=Orden.CANAL_LOCAL,
        )
        item = OrdenItem(orden=orden, menu=self.menu_a, cantidad=1)
        item.save()
        self.assertEqual(item.precio_unitario, Decimal("10990.00"))

    def test_orden_item_fallback_cuando_tier_no_disponible(self):
        self.crear_tier_menu(precio=Decimal("12490.00"), disponible=False)
        orden = Orden.objects.create(
            restaurante=self.tenant_a,
            cliente="Cliente Uber",
            canal_venta=Orden.CANAL_UBER_EATS,
        )
        item = OrdenItem(orden=orden, menu=self.menu_a, cantidad=1)
        item.save()
        self.assertEqual(item.precio_unitario, Decimal("10990.00"))


class MotorDescuentosTests(TestCase):
    """Aritmética Decimal del motor de promociones (sin drift de redondeo)."""

    def test_2x1_por_cantidad(self):
        precio = Decimal("8990.00")
        esperados = {
            1: Decimal("0.00"),
            2: Decimal("8990.00"),
            3: Decimal("8990.00"),
            4: Decimal("17980.00"),
            5: Decimal("17980.00"),
        }
        for cantidad, esperado in esperados.items():
            with self.subTest(cantidad=cantidad):
                self.assertEqual(
                    calcular_descuento_promocion(precio, cantidad, "2X1"),
                    esperado,
                )

    def test_2x1_con_precio_con_centavos(self):
        precio = Decimal("1990.50")
        self.assertEqual(
            calcular_descuento_promocion(precio, 4, "2X1"), Decimal("3981.00")
        )

    def test_descuento_pct_15(self):
        self.assertEqual(
            calcular_descuento_promocion(
                Decimal("10990.00"), 1, "DESCUENTO_PCT", Decimal("15.00")
            ),
            Decimal("1648.50"),
        )

    def test_descuento_pct_33_33(self):
        # 8990.00 * 33.33% = 2996.367 -> 2996.37 (ROUND_HALF_UP)
        self.assertEqual(
            calcular_descuento_promocion(
                Decimal("8990.00"), 1, "DESCUENTO_PCT", Decimal("33.33")
            ),
            Decimal("2996.37"),
        )

    def test_descuento_pct_acotado_a_cien(self):
        self.assertEqual(
            calcular_descuento_promocion(
                Decimal("5000.00"), 2, "DESCUENTO_PCT", Decimal("150.00")
            ),
            Decimal("10000.00"),
        )

    def test_precio_promocional_ahorro(self):
        # 8990 -> 6990 => 2000 de ahorro por unidad, 4000 por 2 unidades.
        self.assertEqual(
            calcular_descuento_promocion(
                Decimal("8990.00"), 2, "PRECIO_PROMO", Decimal("6990.00")
            ),
            Decimal("4000.00"),
        )

    def test_precio_promocional_invalido_no_genera_descuento(self):
        self.assertEqual(
            calcular_descuento_promocion(
                Decimal("8990.00"), 2, "PRECIO_PROMO", Decimal("9990.00")
            ),
            Decimal("0.00"),
        )
        self.assertEqual(
            calcular_descuento_promocion(Decimal("8990.00"), 2, "PRECIO_PROMO", None),
            Decimal("0.00"),
        )

    def test_ninguna_y_cantidad_invalida(self):
        self.assertEqual(
            calcular_descuento_promocion(Decimal("8990.00"), 3, "NINGUNA"), Decimal("0.00")
        )
        self.assertEqual(
            calcular_descuento_promocion(Decimal("8990.00"), 0, "2X1"), Decimal("0.00")
        )
        self.assertEqual(
            calcular_descuento_promocion(Decimal("0.00"), 2, "2X1"), Decimal("0.00")
        )

    def test_etiquetas_promocion(self):
        self.assertEqual(etiqueta_promocion("NINGUNA"), "")
        self.assertEqual(etiqueta_promocion("2X1"), "2x1")
        self.assertEqual(etiqueta_promocion("DESCUENTO_PCT", Decimal("20.00")), "-20%")
        self.assertEqual(etiqueta_promocion("DESCUENTO_PCT", Decimal("33.33")), "-33.33%")
        self.assertEqual(etiqueta_promocion("PRECIO_PROMO", Decimal("6990.00")), "Promo $6.990")

    def test_resolver_precio_y_promo_con_tier(self):
        class TierFalso:
            disponible = True
            precio = Decimal("8990.00")
            tipo_promocion = "2X1"
            valor_promocion = None

        resuelto = resolver_precio_y_promo_item(Decimal("7900.00"), 2, TierFalso())
        self.assertEqual(resuelto["precio_unitario"], Decimal("8990.00"))
        self.assertEqual(resuelto["subtotal_bruto"], Decimal("17980.00"))
        self.assertEqual(resuelto["descuento_promocion"], Decimal("8990.00"))
        self.assertEqual(resuelto["subtotal_neto"], Decimal("8990.00"))
        self.assertEqual(resuelto["etiqueta_promocion"], "2x1")

    def test_resolver_precio_sin_tier(self):
        resuelto = resolver_precio_y_promo_item(Decimal("7900.00"), 3, None)
        self.assertEqual(resuelto["precio_unitario"], Decimal("7900.00"))
        self.assertEqual(resuelto["descuento_promocion"], Decimal("0.00"))
        self.assertEqual(resuelto["subtotal_neto"], Decimal("23700.00"))
        self.assertEqual(resuelto["etiqueta_promocion"], "")


class SerializarPreciosCanalesTests(DeliveryPricingBaseTestCase):
    """Mapa de precios por canal para el POS: rendimiento y aislamiento."""

    def test_serializar_usa_dos_queries_y_aisla_tenants(self):
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_a,
            canal="UberEats",
            precio=Decimal("8990.00"),
            tipo_promocion=PlatoPrecioCanal.PROMO_2X1,
        )
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_a,
            canal="Local",
            precio=Decimal("7990.00"),
        )
        MenuPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            menu=self.menu_a,
            canal="UberEats",
            precio=Decimal("12490.00"),
            tipo_promocion=MenuPrecioCanal.PROMO_DESCUENTO_PCT,
            valor_promocion=Decimal("15.00"),
        )

        # Tiers del otro tenant: nunca deben aparecer en el mapa del tenant A.
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_b,
            plato=self.plato_b,
            canal="UberEats",
            precio=Decimal("9990.00"),
        )
        MenuPrecioCanal.objects.create(
            restaurante=self.tenant_b,
            menu=self.menu_b,
            canal="UberEats",
            precio=Decimal("14990.00"),
        )

        self._set_tenant(self.tenant_a)
        with self.assertNumQueries(2):
            mapa = serializar_precios_canales_pos(self.tenant_a)

        self.assertEqual(set(mapa.keys()), {"plato", "menu"})
        self.assertEqual(set(mapa["plato"].keys()), {str(self.plato_a.id)})
        self.assertEqual(set(mapa["menu"].keys()), {str(self.menu_a.id)})

        tier_uber = mapa["plato"][str(self.plato_a.id)]["UberEats"]
        self.assertEqual(tier_uber["precio"], "8990.00")
        self.assertTrue(tier_uber["disponible"])
        self.assertEqual(tier_uber["tipo_promocion"], "2X1")
        self.assertIsNone(tier_uber["valor_promocion"])
        self.assertEqual(tier_uber["etiqueta_promocion"], "2x1")
        self.assertEqual(mapa["plato"][str(self.plato_a.id)]["Local"]["precio"], "7990.00")

        tier_menu = mapa["menu"][str(self.menu_a.id)]["UberEats"]
        self.assertEqual(tier_menu["precio"], "12490.00")
        self.assertEqual(tier_menu["valor_promocion"], "15.00")
        self.assertEqual(tier_menu["etiqueta_promocion"], "-15%")

        # Aislamiento: ids del tenant B ausentes.
        self.assertNotIn(str(self.plato_b.id), mapa["plato"])
        self.assertNotIn(str(self.menu_b.id), mapa["menu"])

    def test_serializar_sin_tiers_devuelve_mapas_vacios(self):
        self._set_tenant(self.tenant_a)
        with self.assertNumQueries(2):
            mapa = serializar_precios_canales_pos(self.tenant_a)
        self.assertEqual(mapa, {"plato": {}, "menu": {}})
