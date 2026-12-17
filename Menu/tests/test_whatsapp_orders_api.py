"""
Tests de la ingesta fail-closed de órdenes WhatsApp (`POST /api/integrations/whatsapp/orders/`).

Cobertura:
1. Creación válida firmada (HMAC-SHA256 + ventana ±300s): 201, ítems plato + combo,
   notas, teléfono, `comanda_impresa_en is None`, total Decimal exacto.
2. Idempotencia por `order_id_externo` -> 200 `repetido=True`, sin filas duplicadas.
3. Auth fail-closed -> 401 ante headers ausentes, key desconocida, integración
   inactiva, timestamp vencido (-301s / +301s) y firma alterada.
4. Aislamiento multi-tenant: `restaurante_id` en payload/query se ignora y un
   `pos_id` de otro tenant devuelve 400 `item_not_found`.
5. `409 ITEM_OUT_OF_STOCK` estructurado para plato `agotado`, plato `activo=False`
   y combo `agotado`.
6. Dos líneas del mismo plato con notas distintas se persisten como 2 `OrdenItem`.
7. Regla `modulo_cajeros`: turno=None con módulo off; turno abierto se asocia con
   módulo on; nunca se inventa turno.
8. `bot_total_mismatch` se reporta fielmente en True y False.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal

from django.test import Client, TestCase

from Menu.models import (
    Cajero,
    IntegracionWhatsApp,
    Menu,
    Orden,
    OrdenItem,
    Plato,
    Restaurante,
    TurnoCaja,
)

WHATSAPP_ORDERS_PATH = "/api/integrations/whatsapp/orders/"
WEBHOOK_SECRET = "wa-super-secret-para-tests"
KEY_ID = "wa_test_key_id_001"


def _firmar(secret: str, timestamp: str, body: bytes) -> str:
    mensaje = f"{timestamp}.".encode("utf-8") + body
    return "sha256=" + hmac.new(
        secret.encode("utf-8"), mensaje, hashlib.sha256
    ).hexdigest()


class WhatsAppOrdersApiTests(TestCase):
    def setUp(self):
        self.tenant_a = Restaurante.objects.create(nombre="WA Tenant A", slug="wa-tenant-a")
        self.tenant_b = Restaurante.objects.create(nombre="WA Tenant B", slug="wa-tenant-b")

        self.integracion_a = IntegracionWhatsApp.all_objects.create(
            restaurante=self.tenant_a, activo=True, key_id=KEY_ID
        )
        self.integracion_a.set_webhook_secret(WEBHOOK_SECRET)
        self.integracion_a.save()

        self.plato_a = Plato.all_objects.create(
            nombre="Colación Chaumín",
            valor=Decimal("5500.00"),
            restaurante=self.tenant_a,
        )
        self.combo_a = Menu.all_objects.create(
            nombre="Promo 2 Bao zi",
            precio_menus=Decimal("4980.00"),
            restaurante=self.tenant_a,
        )
        self.combo_a.platos.add(self.plato_a)

        self.plato_b = Plato.all_objects.create(
            nombre="Plato Tenant B",
            valor=Decimal("9999.00"),
            restaurante=self.tenant_b,
        )

        self.client = Client()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _payload(self, **overrides):
        base = {
            "order_id_externo": "ORD-261215-A1B2",
            "cliente": "Juan Perez",
            "telefono_cliente": "+56912345678",
            "detalles_entrega": "Retira en 20 min",
            "bot_total_clp": "15980",
            "items": [
                {
                    "kind": "plato",
                    "pos_id": self.plato_a.id,
                    "nombre": "Colación Chaumín",
                    "cantidad": 2,
                    "notas": "sin piña",
                },
                {
                    "kind": "combo",
                    "pos_id": self.combo_a.id,
                    "nombre": "Promo 2 Bao zi",
                    "cantidad": 1,
                    "notas": "1 pollo, 1 cerdo",
                },
            ],
        }
        base.update(overrides)
        return base

    def _post(self, payload, *, key_id=KEY_ID, secret=WEBHOOK_SECRET,
              timestamp=None, signature=None, query=""):
        body = json.dumps(payload).encode("utf-8")
        ts_raw = str(int(time.time()) if timestamp is None else timestamp)
        firma = signature if signature is not None else _firmar(secret, ts_raw, body)
        headers = {}
        if key_id is not None:
            headers["HTTP_X_MAINCH_KEY_ID"] = key_id
        if ts_raw is not None:
            headers["HTTP_X_MAINCH_TIMESTAMP"] = ts_raw
        if firma is not None:
            headers["HTTP_X_MAINCH_SIGNATURE"] = firma
        url = WHATSAPP_ORDERS_PATH + (f"?{query}" if query else "")
        return self.client.post(
            url,
            data=body,
            content_type="application/json",
            **headers,
        )

    # ------------------------------------------------------------------
    # 1. Creación válida
    # ------------------------------------------------------------------
    def test_creacion_valida_201(self):
        resp = self._post(self._payload())
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["repetido"])
        self.assertEqual(data["order_id_externo"], "ORD-261215-A1B2")
        self.assertEqual(data["estado"], Orden.ESTADO_EN_CURSO)
        self.assertEqual(data["canal_venta"], Orden.CANAL_WHATSAPP)
        self.assertEqual(data["monto_total"], "15980.00")
        self.assertFalse(data["bot_total_mismatch"])

        orden = Orden.all_objects.get(pk=data["orden_id"])
        self.assertEqual(orden.restaurante_id, self.tenant_a.id)
        self.assertEqual(orden.telefono_cliente, "+56912345678")
        self.assertEqual(orden.detalles_entrega, "Retira en 20 min")
        self.assertIsNone(orden.comanda_impresa_en)
        self.assertIsNone(orden.turno)
        self.assertIsNone(orden.cajero)
        self.assertEqual(orden.monto_total, Decimal("15980.00"))
        self.assertFalse(orden.es_delivery)

        items = list(OrdenItem.all_objects.filter(orden=orden).order_by("id"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].plato_id, self.plato_a.id)
        self.assertEqual(items[0].notas, "sin piña")
        self.assertEqual(items[0].cantidad, 2)
        self.assertEqual(items[0].precio_unitario, Decimal("5500.00"))
        self.assertEqual(items[0].restaurante_id, self.tenant_a.id)
        self.assertEqual(items[1].menu_id, self.combo_a.id)
        self.assertEqual(items[1].notas, "1 pollo, 1 cerdo")
        self.assertEqual(items[1].precio_unitario, Decimal("4980.00"))

    # ------------------------------------------------------------------
    # 2. Idempotencia
    # ------------------------------------------------------------------
    def test_reintento_idempotente_200(self):
        resp1 = self._post(self._payload())
        self.assertEqual(resp1.status_code, 201)
        orden_id = resp1.json()["orden_id"]

        resp2 = self._post(self._payload())
        self.assertEqual(resp2.status_code, 200)
        data2 = resp2.json()
        self.assertTrue(data2["ok"])
        self.assertTrue(data2["repetido"])
        self.assertEqual(data2["orden_id"], orden_id)

        self.assertEqual(
            Orden.all_objects.filter(restaurante=self.tenant_a, order_id_externo="ORD-261215-A1B2").count(),
            1,
        )
        self.assertEqual(
            OrdenItem.all_objects.filter(orden_id=orden_id).count(),
            2,
        )

    # ------------------------------------------------------------------
    # 3. Auth fail-closed -> 401
    # ------------------------------------------------------------------
    def _assert_unauthorized(self, resp):
        self.assertEqual(resp.status_code, 401)
        data = resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "unauthorized")
        self.assertTrue(data["error"])

    def test_auth_headers_ausentes_401(self):
        self._assert_unauthorized(self._post(self._payload(), key_id=None))

    def test_auth_key_desconocida_401(self):
        self._assert_unauthorized(self._post(self._payload(), key_id="wa_no_existe"))

    def test_auth_integracion_inactiva_401(self):
        self.integracion_a.activo = False
        self.integracion_a.save()
        self._assert_unauthorized(self._post(self._payload()))

    def test_auth_timestamp_expirado_negativo_401(self):
        ts = int(time.time()) - 301
        self._assert_unauthorized(self._post(self._payload(), timestamp=ts))

    def test_auth_timestamp_futuro_401(self):
        ts = int(time.time()) + 301
        self._assert_unauthorized(self._post(self._payload(), timestamp=ts))

    def test_auth_firma_alterada_401(self):
        self._assert_unauthorized(
            self._post(self._payload(), signature="sha256=" + "0" * 64)
        )

    def test_auth_payload_alterado_401(self):
        # Firma válida sobre un body distinto al enviado.
        body_original = json.dumps(self._payload()).encode("utf-8")
        ts = str(int(time.time()))
        firma = _firmar(WEBHOOK_SECRET, ts, body_original)
        body_alterado = json.dumps(self._payload(order_id_externo="HACK")).encode("utf-8")
        resp = self.client.post(
            WHATSAPP_ORDERS_PATH,
            data=body_alterado,
            content_type="application/json",
            HTTP_X_MAINCH_KEY_ID=KEY_ID,
            HTTP_X_MAINCH_TIMESTAMP=ts,
            HTTP_X_MAINCH_SIGNATURE=firma,
        )
        self._assert_unauthorized(resp)

    # ------------------------------------------------------------------
    # 4. Aislamiento multi-tenant
    # ------------------------------------------------------------------
    def test_restaurante_id_en_payload_se_ignora(self):
        payload = self._payload(restaurante_id=self.tenant_b.id)
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 201)
        orden = Orden.all_objects.get(pk=resp.json()["orden_id"])
        self.assertEqual(orden.restaurante_id, self.tenant_a.id)
        self.assertFalse(
            Orden.all_objects.filter(restaurante=self.tenant_b).exists()
        )

    def test_restaurante_id_en_query_se_ignora(self):
        resp = self._post(
            self._payload(),
            query=f"restaurante_id={self.tenant_b.id}",
        )
        self.assertEqual(resp.status_code, 201)
        orden = Orden.all_objects.get(pk=resp.json()["orden_id"])
        self.assertEqual(orden.restaurante_id, self.tenant_a.id)

    def test_pos_id_de_otro_tenant_400_item_not_found(self):
        payload = self._payload(
            items=[
                {
                    "kind": "plato",
                    "pos_id": self.plato_b.id,
                    "nombre": "Plato Tenant B",
                    "cantidad": 1,
                    "notas": "",
                }
            ]
        )
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "item_not_found")
        self.assertEqual(Orden.all_objects.count(), 0)

    # ------------------------------------------------------------------
    # 5. 409 ITEM_OUT_OF_STOCK estructurado
    # ------------------------------------------------------------------
    def _assert_out_of_stock(self, resp, expected_pos_id, expected_kind):
        self.assertEqual(resp.status_code, 409)
        data = resp.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["code"], "ITEM_OUT_OF_STOCK")
        self.assertTrue(data["error"])
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["pos_id"], expected_pos_id)
        self.assertEqual(data["items"][0]["kind"], expected_kind)
        self.assertEqual(Orden.all_objects.count(), 0)

    def test_plato_agotado_409(self):
        self.plato_a.agotado = True
        self.plato_a.save()
        resp = self._post(self._payload(items=[
            {"kind": "plato", "pos_id": self.plato_a.id, "nombre": "Colación Chaumín",
             "cantidad": 1, "notas": ""},
        ]))
        self._assert_out_of_stock(resp, self.plato_a.id, "plato")

    def test_plato_inactivo_409(self):
        self.plato_a.activo = False
        self.plato_a.save()
        resp = self._post(self._payload(items=[
            {"kind": "plato", "pos_id": self.plato_a.id, "nombre": "Colación Chaumín",
             "cantidad": 1, "notas": ""},
        ]))
        self._assert_out_of_stock(resp, self.plato_a.id, "plato")

    def test_combo_agotado_409(self):
        self.combo_a.agotado = True
        self.combo_a.save()
        resp = self._post(self._payload(items=[
            {"kind": "combo", "pos_id": self.combo_a.id, "nombre": "Promo 2 Bao zi",
             "cantidad": 1, "notas": ""},
        ]))
        self._assert_out_of_stock(resp, self.combo_a.id, "combo")

    # ------------------------------------------------------------------
    # 6. Líneas duplicadas con notas distintas
    # ------------------------------------------------------------------
    def test_mismo_plato_notas_distintas_dos_filas(self):
        payload = self._payload(
            bot_total_clp="11000",
            items=[
                {"kind": "plato", "pos_id": self.plato_a.id, "nombre": "Colación Chaumín",
                 "cantidad": 1, "notas": "sin piña"},
                {"kind": "plato", "pos_id": self.plato_a.id, "nombre": "Colación Chaumín",
                 "cantidad": 1, "notas": "extra palta"},
            ],
        )
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 201)
        orden_id = resp.json()["orden_id"]
        items = list(OrdenItem.all_objects.filter(orden_id=orden_id).order_by("id"))
        self.assertEqual(len(items), 2)
        self.assertEqual({i.notas for i in items}, {"sin piña", "extra palta"})
        self.assertEqual(items[0].plato_id, self.plato_a.id)
        self.assertEqual(items[1].plato_id, self.plato_a.id)

    # ------------------------------------------------------------------
    # 7. Regla modulo_cajeros / turno
    # ------------------------------------------------------------------
    def test_modulo_cajeros_off_turno_none(self):
        self.tenant_a.modulo_cajeros = False
        self.tenant_a.save()
        resp = self._post(self._payload())
        self.assertEqual(resp.status_code, 201)
        orden = Orden.all_objects.get(pk=resp.json()["orden_id"])
        self.assertIsNone(orden.turno)

    def test_modulo_cajeros_on_asocia_turno_abierto(self):
        self.tenant_a.modulo_cajeros = True
        self.tenant_a.save()
        cajero = Cajero.all_objects.create(
            nombre="Cajero WA",
            restaurante=self.tenant_a,
        )
        turno = TurnoCaja.all_objects.create(
            restaurante=self.tenant_a,
            cajero=cajero,
            estado=TurnoCaja.ESTADO_ABIERTO,
        )
        resp = self._post(self._payload())
        self.assertEqual(resp.status_code, 201)
        orden = Orden.all_objects.get(pk=resp.json()["orden_id"])
        self.assertEqual(orden.turno_id, turno.id)

    def test_modulo_cajeros_on_sin_turno_abierto_no_inventa(self):
        self.tenant_a.modulo_cajeros = True
        self.tenant_a.save()
        resp = self._post(self._payload())
        self.assertEqual(resp.status_code, 201)
        orden = Orden.all_objects.get(pk=resp.json()["orden_id"])
        self.assertIsNone(orden.turno)

    # ------------------------------------------------------------------
    # 8. bot_total_mismatch
    # ------------------------------------------------------------------
    def test_bot_total_mismatch_true(self):
        payload = self._payload(bot_total_clp="15000")
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["monto_total"], "15980.00")
        self.assertTrue(data["bot_total_mismatch"])

    def test_bot_total_mismatch_false(self):
        payload = self._payload(bot_total_clp="15980")
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(resp.json()["bot_total_mismatch"])

    # ------------------------------------------------------------------
    # 9. Payload inválido (400)
    # ------------------------------------------------------------------
    def test_payload_json_malformado_400(self):
        ts = str(int(time.time()))
        body = b"{esto-no-es-json"
        firma = _firmar(WEBHOOK_SECRET, ts, body)
        resp = self.client.post(
            WHATSAPP_ORDERS_PATH,
            data=body,
            content_type="application/json",
            HTTP_X_MAINCH_KEY_ID=KEY_ID,
            HTTP_X_MAINCH_TIMESTAMP=ts,
            HTTP_X_MAINCH_SIGNATURE=firma,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_payload")

    def test_falta_order_id_externo_400(self):
        payload = self._payload()
        payload.pop("order_id_externo")
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_payload")

    def test_items_vacio_400(self):
        resp = self._post(self._payload(items=[]))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_payload")

    def test_kind_invalido_400(self):
        resp = self._post(self._payload(items=[
            {"kind": "bebida", "pos_id": 1, "cantidad": 1}
        ]))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_payload")

    def test_cantidad_invalida_400(self):
        resp = self._post(self._payload(items=[
            {"kind": "plato", "pos_id": self.plato_a.id, "cantidad": 0}
        ]))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_payload")

    def test_pos_id_inexistente_400_item_not_found(self):
        resp = self._post(self._payload(items=[
            {"kind": "plato", "pos_id": 999999, "cantidad": 1}
        ]))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "item_not_found")

    # ------------------------------------------------------------------
    # 10. Verbo incorrecto
    # ------------------------------------------------------------------
    def test_get_no_permitido_405(self):
        resp = self.client.get(WHATSAPP_ORDERS_PATH)
        self.assertEqual(resp.status_code, 405)

    # ------------------------------------------------------------------
    # 11. @csrf_exempt verificado con CSRF *enforced*
    # ------------------------------------------------------------------
    def test_csrf_exempt_con_enforced_checks(self):
        cliente_estricto = Client(enforce_csrf_checks=True)
        payload = self._payload(order_id_externo="ORD-CSRF-001")
        body = json.dumps(payload).encode("utf-8")
        ts_raw = str(int(time.time()))
        firma = _firmar(WEBHOOK_SECRET, ts_raw, body)
        resp = cliente_estricto.post(
            WHATSAPP_ORDERS_PATH,
            data=body,
            content_type="application/json",
            HTTP_X_MAINCH_KEY_ID=KEY_ID,
            HTTP_X_MAINCH_TIMESTAMP=ts_raw,
            HTTP_X_MAINCH_SIGNATURE=firma,
        )
        self.assertEqual(resp.status_code, 201)
