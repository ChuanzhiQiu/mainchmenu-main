"""
Suite integral de pruebas para la edición de órdenes ``En curso``
(ODD: `odd/tasks/editar-ordenes-en-curso.md`, Tarea T5).

Cubre todas las reglas del dominio:
1. Ciclo de vida y bloqueo de órdenes entregadas/eliminadas/stock/pagos/externas.
2. Regla inteligente de ``agotado`` (bloquea agregar/aumentar, permite mantener/reducir).
3. Multi-tenancy, turno de caja y permisos (cajero abierto, bloqueado, admin).
4. Delivery manual, promociones por canal y liberación de mesas.
5. Pipeline KDS (firma ``kds_sig``) y comanda impresa (``*** COMANDA MODIFICADA ***``).

Todas las pruebas son deterministas y no tocan la red: el adaptador de impresión se
sustituye por un doble de prueba para observar si ``imprimir_comanda`` fue invocado.
"""

import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import (
    Area,
    Cajero,
    Menu,
    Orden,
    OrdenItem,
    Pago,
    PerfilAdministrador,
    Plato,
    PlatoPrecioCanal,
    Restaurante,
    TurnoCaja,
)
from Menu.utils import format_ticket_text

# Doble de prueba de la impresión: registra las órdenes enviadas a cocina.
_RUTA_IMPRIMIR_COMANDA = "Menu.services.order_edit_service.imprimir_comanda"


class _BaseEdicionOrden(TestCase):
    """Fixtures compartidos: dos tenants, catálogo, admin y helpers de sesión."""

    def setUp(self):
        self.tenant_a = Restaurante.objects.create(
            nombre="Tenant Edita A", slug="tenant-edita-a", activo=True
        )
        self.tenant_b = Restaurante.objects.create(
            nombre="Tenant Edita B", slug="tenant-edita-b", activo=True
        )

        self.admin_a = User.objects.create_superuser(
            username="admin_edita_a", password="password123", email="a@edita.cl"
        )
        PerfilAdministrador.objects.create(user=self.admin_a, restaurante=self.tenant_a)

        self.area_a = Area.objects.create(restaurante=self.tenant_a, nombre="Comedor")
        self.area_b = Area.objects.create(restaurante=self.tenant_b, nombre="Comedor B")

        self.plato_a = Plato.objects.create(
            restaurante=self.tenant_a, nombre="Empanada", valor=Decimal("2500.00")
        )
        self.plato_b = Plato.objects.create(
            restaurante=self.tenant_a, nombre="Coca-Cola", valor=Decimal("1500.00")
        )
        self.plato_agotado = Plato.objects.create(
            restaurante=self.tenant_a,
            nombre="Postre Agotado",
            valor=Decimal("1000.00"),
            agotado=True,
        )
        self.menu_a = Menu.objects.create(
            restaurante=self.tenant_a, nombre="Combo Almuerzo", precio_menus=Decimal("6000.00")
        )

        self.plato_b_tenant = Plato.objects.create(
            restaurante=self.tenant_b, nombre="Plato Ajeno", valor=Decimal("3000.00")
        )
        self.menu_b_tenant = Menu.objects.create(
            restaurante=self.tenant_b, nombre="Combo Ajeno", precio_menus=Decimal("7000.00")
        )

        self.admin_b = User.objects.create_superuser(
            username="admin_edita_b", password="password123", email="b@edita.cl"
        )
        PerfilAdministrador.objects.create(user=self.admin_b, restaurante=self.tenant_b)

        self.login_como_admin(self.admin_a, self.tenant_a)

    # ------------------------------------------------------------------ helpers

    def login_como_admin(self, user, tenant):
        """Autentica al usuario y fija la sesión de restaurante del tenant indicado."""
        self.client.force_login(user)
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        session.save()

    def sesion_cajero(self, cajero, turno=None, bloqueado=False):
        """Inyecta la sesión operativa de un cajero (y su turno, si existe)."""
        session = self.client.session
        session["cajero_id"] = cajero.id
        session["turno_id"] = turno.id if turno else None
        session["cajero_bloqueado"] = bloqueado
        session.save()

    def crear_cajero(self, tenant=None, nombre="Cajero Prueba"):
        tenant = tenant or self.tenant_a
        return Cajero.all_objects.create(
            restaurante=tenant,
            nombre=nombre,
            codigo_empleado=f"CAJ-{nombre[:6].upper()}-{tenant.id}",
            pin_hash="hash-de-prueba",
        )

    def crear_turno(self, cajero, tenant=None):
        tenant = tenant or self.tenant_a
        return TurnoCaja.objects.create(
            restaurante=tenant, cajero=cajero, estado=TurnoCaja.ESTADO_ABIERTO
        )

    def crear_orden(self, items, *, tenant=None, **kwargs):
        """
        Crea una orden ``En curso`` con sus ítems, fijando ``monto_total`` desde el
        precio de cada entidad (sin promociones) para partir de un estado conocido.
        """
        tenant = tenant or self.tenant_a
        campos = {
            "restaurante": tenant,
            "cliente": "Cliente Base",
            "canal_venta": Orden.CANAL_LOCAL,
            "estado": Orden.ESTADO_EN_CURSO,
        }
        campos.update(kwargs)
        orden = Orden.all_objects.create(**campos)

        total = Decimal("0.00")
        for tipo, obj, cantidad in items:
            precio = obj.valor if tipo == "plato" else obj.precio_menus
            OrdenItem.all_objects.create(
                restaurante=tenant,
                orden=orden,
                plato=obj if tipo == "plato" else None,
                menu=obj if tipo == "menu" else None,
                cantidad=cantidad,
                precio_unitario=precio,
            )
            total += precio * cantidad

        orden.monto_total = total
        orden.save(update_fields=["monto_total"])
        orden.refresh_from_db()
        return orden

    def url_editar(self, orden, tenant=None):
        tenant = tenant or self.tenant_a
        return f"/r/{tenant.slug}/pedidos/{orden.id}/editar/"

    def post_edicion(self, orden, payload, tenant=None):
        return self.client.post(
            self.url_editar(orden, tenant),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def payload_items(self, *pares):
        """`payload_items(("plato", p, 2))` -> lista de ítems del formato nuevo."""
        return [{"tipo": tipo, "id": obj.id, "cantidad": cant} for tipo, obj, cant in pares]


class CicloDeVidaEdicionTests(_BaseEdicionOrden):
    """Regla 1: solo ``En curso`` es editable; el resto responde con códigos estables."""

    def test_editar_orden_en_curso_aplica_todos_los_cambios(self):
        orden = self.crear_orden(
            [("plato", self.plato_a, 2), ("plato", self.plato_b, 1)]
        )

        with patch(_RUTA_IMPRIMIR_COMANDA) as mock_imprimir:
            resp = self.post_edicion(orden, {
                "cliente": "Cliente Editado",
                "detalles_entrega": "Sin cebolla",
                # Empanada 2 -> 3 (+1), Coca-Cola 1 -> 0 (quitada), Combo nuevo (+1)
                "items": self.payload_items(
                    ("plato", self.plato_a, 3), ("menu", self.menu_a, 1)
                ),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertFalse(data["sin_cambios"])
        self.assertTrue(data["editada"])
        self.assertEqual(data["veces_editada"], 1)

        orden.refresh_from_db()
        self.assertTrue(orden.editada)
        self.assertEqual(orden.veces_editada, 1)
        self.assertIsNotNone(orden.ultima_edicion)
        self.assertEqual(orden.cliente, "Cliente Editado")
        self.assertEqual(orden.detalles_entrega, "Sin cebolla")

        # El total se recalcula con Decimal exacto: 3*2500 + 6000.
        self.assertEqual(orden.monto_total, Decimal("13500.00"))

        # Los ítems se reemplazaron limpiamente y quedaron acotados al tenant.
        items = list(OrdenItem.all_objects.filter(orden=orden))
        self.assertEqual(len(items), 2)
        self.assertEqual(
            sorted((i.plato_id or 0, i.menu_id or 0, i.cantidad) for i in items),
            sorted([(self.plato_a.id, 0, 3), (0, self.menu_a.id, 1)]),
        )
        for item in items:
            self.assertEqual(item.restaurante_id, self.tenant_a.id)

        resumen = {c["texto"] for c in orden.ultimo_cambio_resumen}
        self.assertIn("+1 Empanada", resumen)
        self.assertIn("-1 Coca-Cola", resumen)
        self.assertIn("+1 Combo Almuerzo", resumen)
        self.assertIn("Cliente: Cliente Editado", resumen)
        self.assertIn("Entrega: Sin cebolla", resumen)

        mock_imprimir.assert_called_once()

    def test_orden_completada_no_es_editable(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])
        total_previo = orden.monto_total

        with patch(_RUTA_IMPRIMIR_COMANDA) as mock_imprimir:
            resp = self.post_edicion(orden, {
                "items": self.payload_items(("plato", self.plato_b, 5)),
            })

        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json()["code"], "estado_no_editable")
        orden.refresh_from_db()
        self.assertEqual(orden.monto_total, total_previo)
        self.assertEqual(orden.items.count(), 1)
        self.assertFalse(orden.editada)
        mock_imprimir.assert_not_called()

    def test_get_orden_completada_redirige_al_kds(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])

        resp = self.client.get(self.url_editar(orden))
        self.assertRedirects(
            resp, f"/r/{self.tenant_a.slug}/kds/", fetch_redirect_response=False
        )

    def test_get_ajax_orden_completada_responde_409(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])

        resp = self.client.get(self.url_editar(orden), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "estado_no_editable")

    def test_orden_eliminada_no_es_editable(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        orden.estado = Orden.ESTADO_ELIMINADA
        orden.save(update_fields=["estado"])

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_b, 1))})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "estado_no_editable")

        resp_get = self.client.get(self.url_editar(orden))
        self.assertRedirects(
            resp_get, f"/r/{self.tenant_a.slug}/kds/", fetch_redirect_response=False
        )

    def test_orden_con_stock_descontado_no_es_editable(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)], stock_descontado=True)

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "stock_descontado")

        orden.refresh_from_db()
        self.assertEqual(orden.items.count(), 1)
        self.assertFalse(orden.editada)

    def test_orden_uber_eats_no_es_editable(self):
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)], canal_venta=Orden.CANAL_UBER_EATS
        )

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["code"], "orden_externa")

        resp_get = self.client.get(self.url_editar(orden))
        self.assertRedirects(
            resp_get, f"/r/{self.tenant_a.slug}/kds/", fetch_redirect_response=False
        )

    def test_orden_con_order_id_externo_no_es_editable(self):
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)], order_id_externo="EXT-998877"
        )

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["code"], "orden_externa")

    def test_orden_con_pago_parcial_no_es_editable(self):
        orden = self.crear_orden([("plato", self.plato_a, 2)])
        Pago.all_objects.create(
            restaurante=self.tenant_a,
            orden=orden,
            metodo_pago="Efectivo",
            monto=Decimal("1000.00"),
        )

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 3))})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "tiene_pagos")

        orden.refresh_from_db()
        self.assertEqual(orden.monto_total, Decimal("5000.00"))
        self.assertFalse(orden.editada)

    def test_edicion_sin_items_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {"items": []})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("al menos un ítem", resp.json()["message"])

    def test_descuento_fuera_de_rango_retorna_400_y_no_modifica(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        total_original = orden.monto_total

        resp = self.post_edicion(orden, {
            "descuento": "1e30",
            "items": self.payload_items(("plato", self.plato_a, 2)),
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "descuento_invalido")

        orden.refresh_from_db()
        self.assertEqual(orden.monto_total, total_original)
        self.assertEqual(orden.items.count(), 1)
        self.assertFalse(orden.editada)

    def test_intento_de_cambiar_canal_venta_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {
            "canal_venta": Orden.CANAL_DELIVERY,
            "items": self.payload_items(("plato", self.plato_a, 1)),
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "canal_bloqueado")

        orden.refresh_from_db()
        self.assertEqual(orden.canal_venta, Orden.CANAL_LOCAL)

    def test_edicion_sin_cambios_no_marca_ni_imprime(self):
        orden = self.crear_orden([("plato", self.plato_a, 2), ("plato", self.plato_b, 1)])

        with patch(_RUTA_IMPRIMIR_COMANDA) as mock_imprimir:
            resp = self.post_edicion(orden, {
                "cliente": orden.cliente,
                "items": self.payload_items(
                    ("plato", self.plato_a, 2), ("plato", self.plato_b, 1)
                ),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["sin_cambios"])
        self.assertFalse(data["editada"])
        self.assertEqual(data["veces_editada"], 0)

        orden.refresh_from_db()
        self.assertFalse(orden.editada)
        self.assertEqual(orden.veces_editada, 0)
        self.assertEqual(orden.ultimo_cambio_resumen, [])
        mock_imprimir.assert_not_called()

    def test_segunda_edicion_incrementa_contador_y_reemplaza_resumen(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 3))})
            orden.refresh_from_db()
            primer_resumen = orden.ultimo_cambio_resumen

            resp = self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_b, 2))}
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertEqual(orden.veces_editada, 2)
        self.assertEqual(resp.json()["veces_editada"], 2)

        # El resumen se REEMPLAZA (no se acumula) con el último delta.
        self.assertNotEqual(orden.ultimo_cambio_resumen, primer_resumen)
        textos = {c["texto"] for c in orden.ultimo_cambio_resumen}
        self.assertIn("+2 Coca-Cola", textos)
        self.assertIn("-3 Empanada", textos)


class ReglaAgotadoTests(_BaseEdicionOrden):
    """Regla 2: un producto agotado no puede agregarse ni aumentarse."""

    def test_agregar_plato_agotado_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {
            "items": self.payload_items(
                ("plato", self.plato_a, 1), ("plato", self.plato_agotado, 1)
            ),
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "producto_agotado")

        orden.refresh_from_db()
        self.assertEqual(orden.items.count(), 1)
        self.assertFalse(orden.editada)

    def test_aumentar_plato_agotado_existente_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_agotado, 1)])

        resp = self.post_edicion(orden, {
            "items": self.payload_items(("plato", self.plato_agotado, 2)),
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "producto_agotado")

    def test_mantener_o_reducir_agotado_y_cambiar_otro_es_valido(self):
        orden = self.crear_orden(
            [("plato", self.plato_agotado, 2), ("plato", self.plato_a, 1)]
        )

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": self.payload_items(
                    # Se mantiene el agotado y se agrega un producto disponible.
                    ("plato", self.plato_agotado, 2), ("plato", self.plato_b, 1)
                ),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertTrue(orden.editada)
        # 2*1000 + 1*1500
        self.assertEqual(orden.monto_total, Decimal("3500.00"))

    def test_reducir_cantidad_de_agotado_es_valido(self):
        orden = self.crear_orden([("plato", self.plato_agotado, 3)])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": self.payload_items(("plato", self.plato_agotado, 1)),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertEqual(orden.monto_total, Decimal("1000.00"))


class MultiTenancyTurnoYPermisosTests(_BaseEdicionOrden):
    """Regla 3: aislamiento por tenant, turno de caja y permisos."""

    def test_edicion_cross_tenant_post_retorna_404_y_no_modifica(self):
        orden_b = self.crear_orden(
            [("plato", self.plato_b_tenant, 1)],
            tenant=self.tenant_b,
            cliente="Cliente B",
        )

        # El admin de A intenta editar la orden de B a través de la URL de A.
        resp = self.post_edicion(
            orden_b,
            {"items": self.payload_items(("plato", self.plato_b_tenant, 5))},
            tenant=self.tenant_a,
        )
        self.assertEqual(resp.status_code, 404, resp.content)

        orden_b.refresh_from_db()
        self.assertEqual(orden_b.monto_total, Decimal("3000.00"))
        self.assertEqual(orden_b.items.count(), 1)
        self.assertFalse(orden_b.editada)

    def test_edicion_cross_tenant_get_retorna_404(self):
        orden_b = self.crear_orden(
            [("plato", self.plato_b_tenant, 1)], tenant=self.tenant_b
        )

        resp = self.client.get(self.url_editar(orden_b, tenant=self.tenant_a))
        self.assertEqual(resp.status_code, 404)

    def test_inyeccion_de_plato_ajeno_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {
            "items": self.payload_items(("plato", self.plato_b_tenant, 1)),
        })
        self.assertEqual(resp.status_code, 400)

        orden.refresh_from_db()
        self.assertEqual(orden.items.count(), 1)
        self.assertIn(self.plato_a.id, orden.items.values_list("plato_id", flat=True))

    def test_inyeccion_de_menu_ajeno_retorna_400(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {
            "items": self.payload_items(("menu", self.menu_b_tenant, 1)),
        })
        self.assertEqual(resp.status_code, 400)
        orden.refresh_from_db()
        self.assertEqual(orden.items.count(), 1)

    def test_inyeccion_de_mesa_ajena_retorna_400(self):
        from Menu.models import Mesa

        mesa_b = Mesa.all_objects.create(
            restaurante=self.tenant_b, area=self.area_b, numero="B-1"
        )
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.post_edicion(orden, {
            "mesa_id": mesa_b.id,
            "items": self.payload_items(("plato", self.plato_a, 1)),
        })
        self.assertEqual(resp.status_code, 400)

        orden.refresh_from_db()
        self.assertIsNone(orden.mesa_id)

    def test_cajero_sin_turno_no_puede_editar(self):
        cajero = self.crear_cajero()
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        # Sesión de cajero (no staff) con el módulo habilitado y sin turno abierto.
        self.client.logout()
        session = self.client.session
        session["restaurante_id"] = self.tenant_a.id
        session["active_tenant_slug"] = self.tenant_a.slug
        session["cajero_id"] = cajero.id
        session["turno_id"] = None
        session.save()

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertEqual(resp.json()["code"], "sin_turno")

        orden.refresh_from_db()
        self.assertEqual(orden.items.count(), 1)
        self.assertFalse(orden.editada)

    def test_cajero_bloqueado_retorna_423(self):
        cajero = self.crear_cajero()
        turno = self.crear_turno(cajero)
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        self.client.logout()
        session = self.client.session
        session["restaurante_id"] = self.tenant_a.id
        session["active_tenant_slug"] = self.tenant_a.slug
        session["cajero_id"] = cajero.id
        session["turno_id"] = turno.id
        session["cajero_bloqueado"] = True
        session.save()

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 423, resp.content)
        self.assertEqual(resp.json()["code"], "cajero_bloqueado")
        self.assertTrue(resp.json().get("bloqueado"))

    def test_cajero_con_turno_abierto_puede_editar(self):
        cajero = self.crear_cajero()
        turno = self.crear_turno(cajero)
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        self.client.logout()
        session = self.client.session
        session["restaurante_id"] = self.tenant_a.id
        session["active_tenant_slug"] = self.tenant_a.slug
        session["cajero_id"] = cajero.id
        session["turno_id"] = turno.id
        session["cajero_bloqueado"] = False
        session.save()

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_a, 2))}
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertEqual(orden.monto_total, Decimal("5000.00"))
        self.assertTrue(orden.editada)

    def test_admin_staff_puede_editar_sin_turno(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_a, 2))}
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertTrue(orden.editada)

    def test_get_tenant_scoped_renderiza_pos_en_modo_edicion(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])

        resp = self.client.get(self.url_editar(orden))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Guardar Cambios y Reenviar a Cocina", html)
        # El canal de venta queda bloqueado en modo edición.
        self.assertIn("disabled", html)
        self.assertContains(resp, "orden-editando-data")

    def test_url_tenant_scoped_redirige_al_kds_sin_noreversematch(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])

        resp = self.client.post(
            self.url_editar(orden),
            data=json.dumps({"items": self.payload_items(("plato", self.plato_a, 2))}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 409)

        resp_get = self.client.get(self.url_editar(orden))
        self.assertRedirects(
            resp_get, f"/r/{self.tenant_a.slug}/kds/", fetch_redirect_response=False
        )


class DeliveryPromocionesYMesaTests(_BaseEdicionOrden):
    """Regla 4: delivery manual, precios/promos por canal y liberación de mesas."""

    def test_delivery_manual_es_editable_y_preserva_servicio(self):
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)],
            canal_venta=Orden.CANAL_DELIVERY,
            tipo_servicio="delivery",
            order_id_externo=None,
        )

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "detalles_entrega": "Timbre 3, edificio azul",
                "items": self.payload_items(("plato", self.plato_a, 2)),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertTrue(orden.editada)
        self.assertEqual(orden.tipo_servicio, "delivery")
        self.assertIsNone(orden.mesa_id)
        self.assertEqual(orden.detalles_entrega, "Timbre 3, edificio azul")

    def test_delivery_manual_bloqueado_tras_completarse(self):
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)],
            canal_venta=Orden.CANAL_DELIVERY,
            tipo_servicio="delivery",
        )
        orden.estado = Orden.ESTADO_COMPLETADA
        orden.save(update_fields=["estado"])

        resp = self.post_edicion(orden, {"items": self.payload_items(("plato", self.plato_a, 2))})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "estado_no_editable")

    def test_edicion_recalcula_precio_y_promocion_de_canal(self):
        # Precio de canal Delivery con 2x1: 2 unidades -> se paga 1.
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_a,
            canal=Orden.CANAL_DELIVERY,
            precio=Decimal("3000.00"),
            disponible=True,
            tipo_promocion="2X1",
        )
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)],
            canal_venta=Orden.CANAL_DELIVERY,
            tipo_servicio="delivery",
        )

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_a, 2))}
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()

        # Precio unitario del canal (3000) por 2 unidades = 6000 bruto, 3000 de promo.
        self.assertEqual(orden.monto_total, Decimal("3000.00"))
        self.assertEqual(orden.descuento_promocion, Decimal("3000.00"))

        item = OrdenItem.all_objects.get(orden=orden, plato=self.plato_a)
        self.assertEqual(item.precio_unitario, Decimal("3000.00"))

    def test_cambiar_mesa_actualiza_servicio_y_libera_mesa_anterior(self):
        from Menu.models import Mesa

        mesa_vieja = Mesa.all_objects.create(
            restaurante=self.tenant_a,
            area=self.area_a,
            numero="1",
            estado=Mesa.ESTADO_OCUPADA,
        )
        mesa_nueva = Mesa.all_objects.create(
            restaurante=self.tenant_a,
            area=self.area_a,
            numero="2",
            estado=Mesa.ESTADO_LIBRE,
        )
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)], mesa=mesa_vieja, tipo_servicio="salon"
        )

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "mesa_id": mesa_nueva.id,
                "items": self.payload_items(("plato", self.plato_a, 1)),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertEqual(orden.mesa_id, mesa_nueva.id)
        self.assertEqual(orden.tipo_servicio, "salon")

        mesa_vieja.refresh_from_db()
        self.assertEqual(mesa_vieja.estado, Mesa.ESTADO_LIBRE)

    def test_limpiar_mesa_pasa_a_mostrador_y_libera(self):
        from Menu.models import Mesa

        mesa = Mesa.all_objects.create(
            restaurante=self.tenant_a,
            area=self.area_a,
            numero="7",
            estado=Mesa.ESTADO_OCUPADA,
        )
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)], mesa=mesa, tipo_servicio="salon"
        )

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "mesa_id": None,
                "items": self.payload_items(("plato", self.plato_a, 1)),
            })

        self.assertEqual(resp.status_code, 200, resp.content)
        orden.refresh_from_db()
        self.assertIsNone(orden.mesa_id)
        self.assertEqual(orden.tipo_servicio, "mostrador")

        mesa.refresh_from_db()
        self.assertEqual(mesa.estado, Mesa.ESTADO_LIBRE)


class KdsYComandaTests(_BaseEdicionOrden):
    """Regla 5: invalidación de ``kds_sig``, badges y comanda modificada."""

    def _kds_htmx(self, sig=None):
        params = {"sig": sig} if sig else {}
        return self.client.get(
            f"/r/{self.tenant_a.slug}/kds/", params, HTTP_HX_REQUEST="true"
        )

    def test_kds_sig_se_invalida_ante_intercambio_de_mismo_precio(self):
        plato_igual = Plato.objects.create(
            restaurante=self.tenant_a, nombre="Coca-Cola Zero", valor=Decimal("1500.00")
        )
        orden = self.crear_orden([("plato", self.plato_b, 1)])  # 1500

        primera = self._kds_htmx()
        self.assertEqual(primera.status_code, 200)
        sig = primera.context["kds_sig"]

        # Sin cambios: el polling HTMX debe responder 204.
        self.assertEqual(self._kds_htmx(sig).status_code, 204)

        with patch(_RUTA_IMPRIMIR_COMANDA):
            resp = self.post_edicion(orden, {
                "items": self.payload_items(("plato", plato_igual, 1)),
            })
        self.assertEqual(resp.status_code, 200, resp.content)

        orden.refresh_from_db()
        # El monto total NO cambia: 1500 -> 1500 (por eso la firma debe incluir editada).
        self.assertEqual(orden.monto_total, Decimal("1500.00"))

        segunda = self._kds_htmx(sig)
        self.assertEqual(segunda.status_code, 200, "La firma KDS debe invalidarse")
        html = segunda.content.decode("utf-8")
        self.assertIn("Coca-Cola Zero", html)
        self.assertIn('data-badge="editada"', html)
        self.assertIn("Últimos cambios:", html)
        # Sin signos duplicados: el delta ya viene con su signo.
        self.assertNotIn("+ +1", html)
        self.assertNotIn("− -1", html)
        self.assertNotIn("- -1", html)

    def test_kds_muestra_boton_editar_solo_en_ordenes_editables(self):
        orden_local = self.crear_orden([("plato", self.plato_a, 1)])
        orden_delivery = self.crear_orden(
            [("plato", self.plato_b, 1)],
            canal_venta=Orden.CANAL_DELIVERY,
            tipo_servicio="delivery",
        )
        orden_uber = self.crear_orden(
            [("plato", self.plato_b, 1)], canal_venta=Orden.CANAL_UBER_EATS
        )
        orden_pagada = self.crear_orden([("plato", self.plato_b, 1)])
        Pago.all_objects.create(
            restaurante=self.tenant_a,
            orden=orden_pagada,
            metodo_pago="Efectivo",
            monto=Decimal("500.00"),
        )

        resp = self.client.get(f"/r/{self.tenant_a.slug}/kds/")
        html = resp.content.decode("utf-8")

        self.assertIn(f"/r/{self.tenant_a.slug}/pedidos/{orden_local.id}/editar/", html)
        self.assertIn(f"/r/{self.tenant_a.slug}/pedidos/{orden_delivery.id}/editar/", html)
        self.assertNotIn(f"/r/{self.tenant_a.slug}/pedidos/{orden_uber.id}/editar/", html)
        self.assertNotIn(f"/r/{self.tenant_a.slug}/pedidos/{orden_pagada.id}/editar/", html)

    def test_api_ticket_datos_impresion_expone_metadatos_de_edicion(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)], detalles_entrega="Piso 2")
        with patch(_RUTA_IMPRIMIR_COMANDA):
            self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_a, 3))}
            )

        resp = self.client.get(
            f"/r/{self.tenant_a.slug}/api/ordenes/{orden.id}/datos-impresion/"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()["orden"]
        self.assertTrue(data["editada"])
        self.assertEqual(data["veces_editada"], 1)
        self.assertIn("+2 Empanada", data["cambios"])
        self.assertEqual(data["detalles_entrega"], "Piso 2")

    def test_format_ticket_text_incluye_marca_y_delta(self):
        orden = self.crear_orden([("plato", self.plato_a, 2)])
        with patch(_RUTA_IMPRIMIR_COMANDA):
            self.post_edicion(
                orden, {"items": self.payload_items(("plato", self.plato_a, 3))}
            )

        orden.refresh_from_db()
        texto = format_ticket_text(orden, width=32)
        self.assertIn("*** COMANDA MODIFICADA ***", texto)
        self.assertIn("CAMBIOS:", texto)
        self.assertIn("+1 Empanada", texto)

    def test_ticket_html_incluye_marca_y_linea_de_cambio(self):
        orden = self.crear_orden([("plato", self.plato_a, 2), ("plato", self.plato_b, 2)])
        with patch(_RUTA_IMPRIMIR_COMANDA):
            self.post_edicion(orden, {
                "items": self.payload_items(
                    ("plato", self.plato_a, 3), ("plato", self.plato_b, 1)
                ),
            })

        resp = self.client.get(f"/pedidos/{orden.id}/ticket/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("COMANDA MODIFICADA", html)
        self.assertIn("CAMBIOS", html)
        self.assertIn("+1 Empanada", html)
        self.assertIn("-1 Coca-Cola", html)


class BloqueoPostgresqlSelectForUpdateTests(_BaseEdicionOrden):
    """
    Regresión PostgreSQL: ``FOR UPDATE cannot be applied to the nullable side of
    an outer join``.

    ``Orden.mesa`` es una FK nullable (``null=True``). Si se combina
    ``select_for_update()`` con ``select_related("mesa")``, Django emite un
    ``LEFT OUTER JOIN`` que SQLite ignora pero PostgreSQL rechaza al instante.
    Estas pruebas verifican que la edición de órdenes (con y sin mesa) nunca
    ejecute un ``SELECT ... FOR UPDATE`` sobre un ``OUTER JOIN``.
    """

    def _capturar_queries_edicion(self, orden, payload):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            with patch(_RUTA_IMPRIMIR_COMANDA):
                resp = self.post_edicion(orden, payload)
        return resp, [q["sql"] for q in ctx.captured_queries]

    def _assert_sin_outer_join_en_lock(self, sqls):
        """
        Ningún query de la orden puede arrastrar un OUTER JOIN.

        En PostgreSQL el ``FOR UPDATE`` va en el SQL; en SQLite Django lo omite
        (lo que oculta el bug), por eso se filtran ambos casos: cualquier
        ``SELECT`` sobre ``Menu_orden`` dentro de la edición tampoco debe unir
        ``Menu_mesa`` con un OUTER JOIN.
        """
        lock_queries = [
            sql for sql in sqls
            if "FOR UPDATE" in sql.upper()
            or (
                sql.upper().lstrip().startswith("SELECT")
                and 'FROM "MENU_ORDEN"' in sql.upper()
            )
        ]
        self.assertTrue(
            lock_queries, "Se esperaba al menos un SELECT sobre Menu_orden"
        )
        for sql in lock_queries:
            upper = sql.upper()
            self.assertNotIn(
                "OUTER JOIN",
                upper,
                f"SELECT de orden con OUTER JOIN detectado: {sql}",
            )
            self.assertNotIn(
                "MENU_MESA",
                upper,
                f"El SELECT de la orden no debe unir la tabla de mesas: {sql}",
            )

    def test_edicion_sin_mesa_no_genera_outer_join_en_select_for_update(self):
        orden = self.crear_orden([("plato", self.plato_a, 1)])
        self.assertIsNone(orden.mesa_id)

        resp, sqls = self._capturar_queries_edicion(
            orden,
            {"items": self.payload_items(("plato", self.plato_a, 2))},
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self._assert_sin_outer_join_en_lock(sqls)

    def test_edicion_con_mesa_no_genera_outer_join_en_select_for_update(self):
        from Menu.models import Mesa

        mesa = Mesa.all_objects.create(
            restaurante=self.tenant_a,
            area=self.area_a,
            numero="9",
            estado=Mesa.ESTADO_OCUPADA,
        )
        orden = self.crear_orden(
            [("plato", self.plato_a, 1)], mesa=mesa, tipo_servicio="salon"
        )

        resp, sqls = self._capturar_queries_edicion(
            orden,
            {"items": self.payload_items(("plato", self.plato_a, 2))},
        )

        self.assertEqual(resp.status_code, 200, resp.content)
        self._assert_sin_outer_join_en_lock(sqls)

        # La mesa debe seguir resolviéndose para diff/liberación sin JOIN en lock.
        orden.refresh_from_db()
        self.assertEqual(orden.mesa_id, mesa.id)
        self.assertEqual(orden.tipo_servicio, "salon")

    def test_select_for_update_de_orden_sin_select_related_no_tiene_outer_join(self):
        """Blindaje a nivel de queryset: el patrón correcto no emite OUTER JOIN."""
        from django.db import connection

        orden = self.crear_orden([("plato", self.plato_a, 1)])
        queryset = (
            Orden.all_objects.select_for_update()
            .filter(id=orden.id, restaurante=self.tenant_a)
        )
        sql, params = queryset.query.sql_with_params()
        self.assertNotIn("OUTER JOIN", sql.upper())

        compiler = queryset.query.get_compiler(using=connection.alias)
        compiled_sql, _ = compiler.as_sql()
        self.assertNotIn("OUTER JOIN", compiled_sql.upper())
        # En SQLite el FOR UPDATE se omite, así que solo se asegura que el SQL
        # compile con ``select_for_update`` activo (``select_for_update`` no None).
        self.assertIsNotNone(queryset.query.select_for_update)
