"""
Tests de la Fase 1 de la integración Uber Eats Marketplace.

Cubre:
1. IntegracionUberEats: cifrado/descifrado Fernet, normalización del uber_store_id,
   unicidad del store id entre tenants y aislamiento estricto con TenantManager.
2. UberEatsWebhookEvent: deduplicación por event_id y aislamiento por tenant.
3. Orden: persistencia de campos Uber, UniqueConstraint condicional de order_id_externo
   y compatibilidad con órdenes POS normales sin id externo.
"""

from django.db import IntegrityError, transaction
from django.test import TestCase

from Menu.models import IntegracionUberEats, Orden, Restaurante, UberEatsWebhookEvent
from Menu.tenant_context import set_current_tenant


class UberEatsModelTestBase(TestCase):
    """Crea dos tenants independientes para validar aislamiento."""

    def setUp(self):
        self.tenant_a = Restaurante.objects.create(
            nombre="Mainch Central", slug="mainch-central", activo=True
        )
        self.tenant_b = Restaurante.objects.create(
            nombre="Smash Burger Express", slug="smash-express", activo=True
        )

    def tearDown(self):
        set_current_tenant(None)


class IntegracionUberEatsTests(UberEatsModelTestBase):
    """Pruebas de la configuración de integración por restaurante."""

    def test_credenciales_fernet_roundtrip(self):
        integracion = IntegracionUberEats.objects.create(restaurante=self.tenant_a)
        self.assertEqual(integracion.get_credenciales(), {})
        self.assertFalse(integracion.tiene_credenciales_propias)

        datos = {"client_id": "abc-123", "client_secret": "s3cr3t!", "scopes": ["eats.store"]}
        integracion.set_credenciales(datos)
        integracion.save()

        recargada = IntegracionUberEats.all_objects.get(pk=integracion.pk)
        self.assertNotIn("s3cr3t!", recargada.credenciales_cifradas)
        self.assertTrue(recargada.tiene_credenciales_propias)
        self.assertEqual(recargada.get_credenciales(), datos)

    def test_store_id_vacio_normalizado_a_none_permite_dos_tenants(self):
        integracion_a = IntegracionUberEats.objects.create(
            restaurante=self.tenant_a, uber_store_id=""
        )
        integracion_b = IntegracionUberEats.objects.create(
            restaurante=self.tenant_b, uber_store_id="   "
        )

        self.assertIsNone(integracion_a.uber_store_id)
        self.assertIsNone(integracion_b.uber_store_id)
        self.assertEqual(IntegracionUberEats.all_objects.count(), 2)

    def test_store_id_duplicado_entre_tenants_es_rechazado(self):
        IntegracionUberEats.objects.create(
            restaurante=self.tenant_a, uber_store_id="store-xyz-001"
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                IntegracionUberEats.objects.create(
                    restaurante=self.tenant_b, uber_store_id="store-xyz-001"
                )

    def test_tenant_manager_aisla_integraciones(self):
        IntegracionUberEats.objects.create(
            restaurante=self.tenant_a, uber_store_id="store-a", activa=True
        )
        IntegracionUberEats.objects.create(
            restaurante=self.tenant_b, uber_store_id="store-b", activa=False
        )

        set_current_tenant(self.tenant_a)
        integraciones_a = list(IntegracionUberEats.objects.all())
        self.assertEqual(len(integraciones_a), 1)
        self.assertEqual(integraciones_a[0].restaurante_id, self.tenant_a.id)

        set_current_tenant(self.tenant_b)
        integraciones_b = list(IntegracionUberEats.objects.all())
        self.assertEqual(len(integraciones_b), 1)
        self.assertEqual(integraciones_b[0].restaurante_id, self.tenant_b.id)
        self.assertFalse(integraciones_b[0].activa)

        self.assertEqual(IntegracionUberEats.all_objects.count(), 2)


class UberEatsWebhookEventTests(UberEatsModelTestBase):
    """Pruebas del registro idempotente de webhooks."""

    def test_event_id_unico_rechaza_replay(self):
        UberEatsWebhookEvent.objects.create(
            restaurante=self.tenant_a,
            event_id="evt-0001",
            event_type="orders.notification",
            payload={"order_id": "u-1"},
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                UberEatsWebhookEvent.objects.create(
                    restaurante=self.tenant_a,
                    event_id="evt-0001",
                    event_type="orders.notification",
                    payload={"order_id": "u-1"},
                )

    def test_tenant_manager_aisla_eventos(self):
        UberEatsWebhookEvent.objects.create(
            restaurante=self.tenant_a, event_id="evt-a", event_type="orders.notification"
        )
        UberEatsWebhookEvent.objects.create(
            restaurante=self.tenant_b, event_id="evt-b", event_type="orders.notification"
        )

        set_current_tenant(self.tenant_b)
        eventos = list(UberEatsWebhookEvent.objects.all())
        self.assertEqual(len(eventos), 1)
        self.assertEqual(eventos[0].event_id, "evt-b")

        set_current_tenant(self.tenant_a)
        eventos = list(UberEatsWebhookEvent.objects.all())
        self.assertEqual(len(eventos), 1)
        self.assertEqual(eventos[0].event_id, "evt-a")


class OrdenUberFieldsTests(UberEatsModelTestBase):
    """Pruebas de los campos Uber y del constraint de orden externa."""

    def _crear_orden(self, restaurante, canal=Orden.CANAL_UBER_EATS, **kwargs):
        return Orden.objects.create(
            restaurante=restaurante,
            cliente=kwargs.pop("cliente", "Cliente Uber"),
            canal_venta=canal,
            **kwargs
        )

    def test_campos_uber_se_persisten(self):
        orden = self._crear_orden(
            self.tenant_a,
            order_id_externo="UBER-EXT-1",
            uber_order_state=Orden.UBER_STATE_ACCEPTED,
            uber_display_id="DISP-77",
            uber_metadata={"dropped_at": "lobby", "eater": {"name": "Ana"}},
        )
        recargada = Orden.all_objects.get(pk=orden.pk)
        self.assertEqual(recargada.uber_order_state, Orden.UBER_STATE_ACCEPTED)
        self.assertEqual(recargada.uber_display_id, "DISP-77")
        self.assertEqual(recargada.uber_metadata["dropped_at"], "lobby")
        self.assertTrue(recargada.es_delivery)

    def test_constraint_bloquea_duplicado_en_mismo_tenant_y_canal(self):
        self._crear_orden(self.tenant_a, order_id_externo="UBER-DUP-9")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._crear_orden(self.tenant_a, order_id_externo="UBER-DUP-9")

    def test_mismo_order_id_externo_permitido_en_otro_tenant(self):
        self._crear_orden(self.tenant_a, order_id_externo="SHARED-555")
        orden_b = self._crear_orden(self.tenant_b, order_id_externo="SHARED-555")
        self.assertEqual(orden_b.order_id_externo, "SHARED-555")

    def test_mismo_order_id_externo_permitido_en_distinto_canal(self):
        self._crear_orden(self.tenant_a, canal=Orden.CANAL_UBER_EATS, order_id_externo="CH-1")
        orden = self._crear_orden(
            self.tenant_a, canal=Orden.CANAL_PEDIDOS_YA, order_id_externo="CH-1"
        )
        self.assertEqual(orden.canal_venta, Orden.CANAL_PEDIDOS_YA)

    def test_ordenes_pos_sin_id_externo_no_colisionan(self):
        self._crear_orden(self.tenant_a, canal=Orden.CANAL_LOCAL, order_id_externo=None)
        self._crear_orden(self.tenant_a, canal=Orden.CANAL_LOCAL, order_id_externo=None)
        self._crear_orden(self.tenant_a, canal=Orden.CANAL_LOCAL, order_id_externo="")
        self._crear_orden(self.tenant_a, canal=Orden.CANAL_LOCAL, order_id_externo="")

        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant_a).count(), 4
        )
        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant_a, order_id_externo=None).count(),
            2,
        )
        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant_a, order_id_externo="").count(),
            2,
        )

    def test_orden_sin_campos_uber_tiene_defaults(self):
        orden = self._crear_orden(self.tenant_a, canal=Orden.CANAL_LOCAL)
        self.assertEqual(orden.uber_order_state, "")
        self.assertEqual(orden.uber_display_id, "")
        self.assertEqual(orden.uber_metadata, {})
