"""
Tests del esquema WhatsApp: campos de notas/impresión en Orden/OrdenItem,
modelo IntegracionWhatsApp (cifrado Fernet, generación de credenciales,
aislamiento multi-tenant) y comando configurar_whatsapp_bot.
"""
from __future__ import annotations

from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from Menu.models import (
    IntegracionWhatsApp,
    Orden,
    OrdenItem,
    Plato,
    Restaurante,
)
from Menu.tenant_context import set_current_tenant

from django.utils import timezone


class WhatsAppSchemaFieldsTests(TestCase):
    def setUp(self):
        self.restaurante = Restaurante.objects.create(
            nombre="Tenant WA", slug="tenant-wa"
        )

    def test_orden_nuevos_campos_tienen_defaults(self):
        orden = Orden.objects.create(
            cliente="Cliente WA",
            telefono_cliente="+56912345678",
        )
        self.assertEqual(orden.telefono_cliente, "+56912345678")
        self.assertIsNone(orden.comanda_impresa_en)

        orden_sin_telefono = Orden.objects.create(cliente="Sin Teléfono")
        self.assertEqual(orden_sin_telefono.telefono_cliente, "")
        self.assertIsNone(orden_sin_telefono.comanda_impresa_en)

    def test_orden_persiste_telefono_y_comanda_impresa_en(self):
        orden = Orden.objects.create(cliente="Con Teléfono")
        ahora = timezone.now()
        orden.telefono_cliente = "+56999998888"
        orden.comanda_impresa_en = ahora
        orden.save()

        recargada = Orden.all_objects.get(pk=orden.pk)
        self.assertEqual(recargada.telefono_cliente, "+56999998888")
        self.assertEqual(recargada.comanda_impresa_en, ahora)

    def test_item_notas_default_y_persistencia(self):
        orden = Orden.all_objects.create(
            cliente="Orden Notas", restaurante=self.restaurante
        )
        plato = Plato.all_objects.create(
            nombre="Plato Notas",
            valor=Decimal("1000.00"),
            restaurante=self.restaurante,
        )

        item_default = OrdenItem.all_objects.create(
            restaurante=self.restaurante,
            orden=orden,
            plato=plato,
            cantidad=1,
            precio_unitario=Decimal("1000.00"),
        )
        self.assertEqual(item_default.notas, "")

        item_con_notas = OrdenItem.all_objects.create(
            restaurante=self.restaurante,
            orden=orden,
            plato=plato,
            cantidad=2,
            precio_unitario=Decimal("1000.00"),
            notas="sin cebolla",
        )
        recargado = OrdenItem.all_objects.get(pk=item_con_notas.pk)
        self.assertEqual(recargado.notas, "sin cebolla")


class IntegracionWhatsAppModelTests(TestCase):
    def setUp(self):
        self.tenant_a = Restaurante.objects.create(nombre="WA A", slug="wa-a")
        self.tenant_b = Restaurante.objects.create(nombre="WA B", slug="wa-b")

    def test_set_y_get_webhook_secret_roundtrip(self):
        integracion = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a
        )
        self.assertEqual(integracion.get_webhook_secret(), "")

        integracion.set_webhook_secret("secreto-super-seguro")
        self.assertNotIn("secreto-super-seguro", integracion.credenciales_cifradas)
        integracion.save()

        recargada = IntegracionWhatsApp.all_objects.get(pk=integracion.pk)
        self.assertEqual(recargada.get_webhook_secret(), "secreto-super-seguro")
        self.assertTrue(recargada.tiene_credenciales_propias)

    def test_set_webhook_secret_vacio_limpia_credenciales(self):
        integracion = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a
        )
        integracion.set_webhook_secret("algo")
        self.assertTrue(integracion.credenciales_cifradas)
        integracion.set_webhook_secret("")
        self.assertEqual(integracion.credenciales_cifradas, "")

    def test_get_webhook_secret_resiliente_a_token_invalido(self):
        integracion = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a,
            credenciales_cifradas="esto-no-es-un-token-fernet",
        )
        self.assertEqual(integracion.get_webhook_secret(), "")

    def test_save_autogenera_key_id_si_esta_vacio(self):
        integracion = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a
        )
        self.assertTrue(integracion.key_id.startswith("wa_"))
        self.assertEqual(len(integracion.key_id), len("wa_") + 32)

    def test_generar_credenciales_unicas_entre_tenants(self):
        integracion_a = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a
        )
        integracion_b = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_b
        )

        key_a, secret_a = integracion_a.generar_credenciales()
        key_b, secret_b = integracion_b.generar_credenciales()

        self.assertNotEqual(key_a, key_b)
        self.assertNotEqual(secret_a, secret_b)
        self.assertTrue(key_a.startswith("wa_"))
        self.assertEqual(len(secret_a), 64)
        self.assertTrue(integracion_a.activo)
        self.assertTrue(integracion_b.activo)

        integracion_a.refresh_from_db()
        self.assertEqual(integracion_a.get_webhook_secret(), secret_a)
        self.assertNotEqual(integracion_a.credenciales_cifradas, secret_a)

    def test_tenant_manager_aisla_consultas(self):
        IntegracionWhatsApp.all_objects.create(restaurante=self.tenant_a)
        IntegracionWhatsApp.all_objects.create(restaurante=self.tenant_b)

        self.assertEqual(IntegracionWhatsApp.all_objects.count(), 2)

        set_current_tenant(self.tenant_a)
        try:
            visibles = list(IntegracionWhatsApp.objects.all())
        finally:
            set_current_tenant(None)

        self.assertEqual(len(visibles), 1)
        self.assertEqual(visibles[0].restaurante_id, self.tenant_a.id)


class ConfigurarWhatsAppBotCommandTests(TestCase):
    def setUp(self):
        self.restaurante = Restaurante.objects.create(
            nombre="Bot Tenant", slug="bot-tenant"
        )

    def _call(self, *args):
        out = StringIO()
        call_command("configurar_whatsapp_bot", *args, stdout=out)
        return out.getvalue()

    def test_slug_inexistente_lanza_command_error(self):
        with self.assertRaises(CommandError):
            self._call("--slug", "no-existe")

    def test_crea_integracion_e_imprime_credenciales(self):
        output = self._call("--slug", "bot-tenant")

        integracion = IntegracionWhatsApp.all_objects.get(
            restaurante=self.restaurante
        )
        self.assertIn(f"KEY_ID={integracion.key_id}", output)
        self.assertIn("WEBHOOK_SECRET=", output)
        self.assertTrue(integracion.key_id.startswith("wa_"))
        self.assertTrue(integracion.credenciales_cifradas)
        self.assertTrue(integracion.get_webhook_secret())

    def test_rotar_genera_nuevas_credenciales(self):
        self._call("--slug", "bot-tenant", "--activar")
        integracion = IntegracionWhatsApp.all_objects.get(
            restaurante=self.restaurante
        )
        key_original = integracion.key_id
        secret_original = integracion.get_webhook_secret()

        self._call("--slug", "bot-tenant", "--rotar")

        integracion.refresh_from_db()
        self.assertNotEqual(integracion.key_id, key_original)
        self.assertNotEqual(integracion.get_webhook_secret(), secret_original)

    def test_desactivar_marca_inactivo_sin_rotar(self):
        self._call("--slug", "bot-tenant", "--activar")
        integracion = IntegracionWhatsApp.all_objects.get(
            restaurante=self.restaurante
        )
        key_original = integracion.key_id

        self._call("--slug", "bot-tenant", "--desactivar")

        integracion.refresh_from_db()
        self.assertFalse(integracion.activo)
        self.assertEqual(integracion.key_id, key_original)

    def test_activar_y_desactivar_juntos_lanza_error(self):
        with self.assertRaises(CommandError):
            self._call("--slug", "bot-tenant", "--activar", "--desactivar")
