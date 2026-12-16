"""
Tests de edición de órdenes ``En curso`` originadas por WhatsApp.

Cubre la Tarea 3 (integración WhatsApp -> POS):
1. Una orden ``CANAL_WHATSAPP`` con ``order_id_externo`` (id del bot) SÍ es editable
   mientras esté ``En curso``, sin ``stock_descontado`` y sin pagos.
2. Las líneas de ``OrdenItem`` conservan sus ``notas`` al agregar/retirar otros ítems.
3. Dos líneas del mismo producto con notas distintas siguen siendo dos filas
   independientes después de editar.
4. El resumen de comanda modificada incluye las notas cuando cambian.
5. Los canales externos (UberEats, PedidosYa y cualquier orden con ``order_id_externo``
   que no sea WhatsApp) siguen respondiendo 403 ``orden_externa``.
6. Órdenes WhatsApp pagadas o con inventario descontado siguen bloqueadas.
7. ``_orden_editando_json`` y ``api_ticket_datos_impresion`` exponen ``notas`` y los
   metadatos del pedido WhatsApp (canal, id externo, teléfono).
"""

import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import (
    Orden,
    OrdenItem,
    Pago,
    PerfilAdministrador,
    Plato,
    Restaurante,
)
from Menu.services.order_edit_service import formatear_resumen_cambio

_RUTA_IMPRIMIR_COMANDA = "Menu.services.order_edit_service.imprimir_comanda"


class _BaseWhatsAppEdicion(TestCase):
    def setUp(self):
        self.tenant = Restaurante.objects.create(
            nombre="Tenant WA Edita", slug="tenant-wa-edita", activo=True
        )
        self.admin = User.objects.create_superuser(
            username="admin_wa_edita", password="password123", email="wa@edita.cl"
        )
        PerfilAdministrador.objects.create(user=self.admin, restaurante=self.tenant)

        self.baozis = Plato.all_objects.create(
            restaurante=self.tenant, nombre="Bao zi", valor=Decimal("2500.00")
        )
        self.te = Plato.all_objects.create(
            restaurante=self.tenant, nombre="Té helado", valor=Decimal("1200.00")
        )

        self.client.force_login(self.admin)
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["active_tenant_slug"] = self.tenant.slug
        session.save()

    # ------------------------------------------------------------------ helpers
    def crear_orden_whatsapp(self, items, **kwargs):
        """
        Crea una orden WhatsApp ``En curso``.

        ``items`` es una lista de ``(plato, cantidad, notas)``.
        """
        campos = {
            "restaurante": self.tenant,
            "cliente": "Juan Pérez",
            "canal_venta": Orden.CANAL_WHATSAPP,
            "estado": Orden.ESTADO_EN_CURSO,
            "order_id_externo": "ORD-261215-A1B2",
            "telefono_cliente": "+56912345678",
            "detalles_entrega": "Retira en 20 min",
        }
        campos.update(kwargs)
        orden = Orden.all_objects.create(**campos)

        total = Decimal("0.00")
        for plato, cantidad, notas in items:
            OrdenItem.all_objects.create(
                restaurante=self.tenant,
                orden=orden,
                plato=plato,
                cantidad=cantidad,
                precio_unitario=plato.valor,
                notas=notas,
            )
            total += plato.valor * cantidad

        orden.monto_total = total
        orden.save(update_fields=["monto_total"])
        orden.refresh_from_db()
        return orden

    def url_editar(self, orden):
        return f"/r/{self.tenant.slug}/pedidos/{orden.id}/editar/"

    def post_edicion(self, orden, payload):
        return self.client.post(
            self.url_editar(orden),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def items_orden(self, orden):
        return list(
            OrdenItem.all_objects.filter(orden=orden, restaurante=self.tenant).order_by("id")
        )


class EdicionOrdenWhatsAppTests(_BaseWhatsAppEdicion):
    """La orden WhatsApp con id externo es editable y preserva notas."""

    def test_editar_orden_whatsapp_en_curso_con_id_externo(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "1 pollo, 1 cerdo")])

        with patch(_RUTA_IMPRIMIR_COMANDA) as mock_imprimir:
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": "1 pollo, 1 cerdo"},
                    {"tipo": "plato", "id": self.te.id, "cantidad": 1, "notas": ""},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertFalse(data["sin_cambios"])

        orden.refresh_from_db()
        self.assertTrue(orden.editada)
        self.assertEqual(orden.veces_editada, 1)
        # 2500 + 1200 con Decimal exacto.
        self.assertEqual(orden.monto_total, Decimal("3700.00"))

        items = self.items_orden(orden)
        self.assertEqual(len(items), 2)
        notas_por_plato = {(i.plato_id, i.notas) for i in items}
        self.assertEqual(
            notas_por_plato,
            {(self.baozis.id, "1 pollo, 1 cerdo"), (self.te.id, "")},
        )
        mock_imprimir.assert_called_once()

    def test_dos_lineas_mismo_plato_con_notas_distintas_siguen_separadas(self):
        orden = self.crear_orden_whatsapp([
            (self.baozis, 1, "1 pollo, 1 cerdo"),
            (self.baozis, 1, "solo verduras"),
        ])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": "1 pollo, 1 cerdo"},
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": "solo verduras"},
                    {"tipo": "plato", "id": self.te.id, "cantidad": 1, "notas": ""},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        items = self.items_orden(orden)
        filas_baozis = [i for i in items if i.plato_id == self.baozis.id]
        self.assertEqual(len(filas_baozis), 2)
        self.assertEqual(
            {i.notas for i in filas_baozis}, {"1 pollo, 1 cerdo", "solo verduras"}
        )

    def test_mismo_plato_misma_nota_se_consolida(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "extra palta")])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 2,
                     "notas": "extra palta"},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        items = self.items_orden(orden)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].cantidad, 2)
        self.assertEqual(items[0].notas, "extra palta")

    def test_quitar_plato_preserva_notas_restantes(self):
        orden = self.crear_orden_whatsapp([
            (self.baozis, 1, "sin cebolla"),
            (self.te, 1, "sin hielo"),
        ])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": "sin cebolla"},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        items = self.items_orden(orden)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].plato_id, self.baozis.id)
        self.assertEqual(items[0].notas, "sin cebolla")

    def test_notas_se_recortan_y_limitan_a_255(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "")])
        notas_largas = "  " + ("x" * 300) + "  "

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": notas_largas},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        items = self.items_orden(orden)
        self.assertEqual(items[0].notas, "x" * 255)


class ResumenComandaNotasTests(_BaseWhatsAppEdicion):
    """El resumen de la comanda modificada incluye las notas de la línea."""

    def test_resumen_incluye_notas_cuando_se_agrega(self):
        texto = formatear_resumen_cambio({
            "accion": "agregar",
            "delta": 1,
            "nombre": "Bao zi",
            "notas": "1 pollo, 1 cerdo",
        })
        self.assertEqual(texto, "+1 Bao zi (1 pollo, 1 cerdo)")

        sin_notas = formatear_resumen_cambio({
            "accion": "agregar",
            "delta": 2,
            "nombre": "Bao zi",
            "notas": "",
        })
        self.assertEqual(sin_notas, "+2 Bao zi")

    def test_edicion_registra_notas_en_ultimo_cambio_resumen(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "solo verduras")])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": [
                    {"tipo": "plato", "id": self.baozis.id, "cantidad": 1,
                     "notas": "solo verduras"},
                    {"tipo": "plato", "id": self.te.id, "cantidad": 1,
                     "notas": "sin hielo"},
                ],
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        textos = {c["texto"] for c in orden.ultimo_cambio_resumen}
        self.assertIn("+1 Té helado (sin hielo)", textos)

    def test_json_orden_editando_y_ticket_exponen_notas_y_metadatos(self):
        orden = self.crear_orden_whatsapp([
            (self.baozis, 1, "1 pollo, 1 cerdo"),
        ])

        resp_get = self.client.get(self.url_editar(orden))
        self.assertEqual(resp_get.status_code, 200)
        html = resp_get.content.decode("utf-8")
        self.assertIn("1 pollo, 1 cerdo", html)
        self.assertIn("orden-editando-data", html)

        resp_ticket = self.client.get(
            f"/r/{self.tenant.slug}/api/ordenes/{orden.id}/datos-impresion/"
        )
        self.assertEqual(resp_ticket.status_code, 200, resp_ticket.content)
        data = resp_ticket.json()["orden"]
        self.assertEqual(data["items"][0]["notas"], "1 pollo, 1 cerdo")
        self.assertEqual(data["canal_venta"], Orden.CANAL_WHATSAPP)
        self.assertEqual(data["order_id_externo"], "ORD-261215-A1B2")
        self.assertEqual(data["telefono_cliente"], "+56912345678")
        self.assertIn("comanda_impresa_en", data)

        # Serialización interna del modo edición del POS.
        from Menu.views import _orden_editando_json
        orden_json = _orden_editando_json(orden)
        self.assertEqual(orden_json["items"][0]["notas"], "1 pollo, 1 cerdo")
        self.assertEqual(orden_json["canal_venta"], Orden.CANAL_WHATSAPP)


class BloqueosEdicionExternaTests(_BaseWhatsAppEdicion):
    """Los canales externos y las órdenes cerradas siguen bloqueados."""

    def _assert_orden_externa(self, orden):
        resp = self.post_edicion(orden, {
            "items": [{"tipo": "plato", "id": self.baozis.id, "cantidad": 2}],
        })
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(resp.json()["code"], "orden_externa")

    def test_uber_eats_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp(
            [(self.baozis, 1, "")], canal_venta=Orden.CANAL_UBER_EATS,
            order_id_externo="",
        )
        self._assert_orden_externa(orden)

    def test_pedidos_ya_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp(
            [(self.baozis, 1, "")], canal_venta=Orden.CANAL_PEDIDOS_YA,
            order_id_externo="",
        )
        self._assert_orden_externa(orden)

    def test_orden_local_con_id_externo_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp(
            [(self.baozis, 1, "")], canal_venta=Orden.CANAL_LOCAL,
            order_id_externo="EXT-998877",
        )
        self._assert_orden_externa(orden)

    def test_whatsapp_pagada_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "sin piña")])
        Pago.all_objects.create(
            restaurante=self.tenant, orden=orden, metodo_pago="Efectivo",
            monto=Decimal("1000.00"),
        )

        resp = self.post_edicion(orden, {
            "items": [{"tipo": "plato", "id": self.baozis.id, "cantidad": 2}],
        })
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json()["code"], "tiene_pagos")

        items = self.items_orden(orden)
        self.assertEqual(items[0].cantidad, 1)
        self.assertEqual(items[0].notas, "sin piña")

    def test_whatsapp_stock_descontado_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp(
            [(self.baozis, 1, "")], stock_descontado=True
        )
        resp = self.post_edicion(orden, {
            "items": [{"tipo": "plato", "id": self.baozis.id, "cantidad": 2}],
        })
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json()["code"], "stock_descontado")

    def test_whatsapp_completada_sigue_bloqueada(self):
        orden = self.crear_orden_whatsapp([(self.baozis, 1, "")])
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])

        resp = self.post_edicion(orden, {
            "items": [{"tipo": "plato", "id": self.baozis.id, "cantidad": 2}],
        })
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json()["code"], "estado_no_editable")
