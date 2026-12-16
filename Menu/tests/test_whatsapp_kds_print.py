"""
Tarea 4: impresión directa ESC/POS de comandas WhatsApp desde el KDS.

Cubre:
1. ``marcar_comanda_impresa``: setea timestamp, es idempotente, bloquea
   cross-tenant (404) y exige sesión de restaurante.
2. ``api_whatsapp_pendientes_impresion``: sólo devuelve órdenes WhatsApp
   ``En curso`` sin imprimir del tenant activo.
3. ``ticket_orden``: incluye notas en <strong>, folio externo y teléfono.
4. KDS (``inicio``): muestra SIN IMPRIMIR, notas, folio externo y cambia la
   firma (``kds_sig``) al marcar la comanda como impresa.
"""

import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import (
    Orden,
    OrdenItem,
    PerfilAdministrador,
    Plato,
    Restaurante,
)


class _BaseKdsPrint(TestCase):
    def setUp(self):
        self.tenant = Restaurante.objects.create(
            nombre="Tenant KDS Print", slug="tenant-kds-print", activo=True
        )
        self.otro = Restaurante.objects.create(
            nombre="Tenant KDS Otro", slug="tenant-kds-otro", activo=True
        )
        self.admin = User.objects.create_superuser(
            username="admin_kds_print", password="password123", email="kds@print.cl"
        )
        PerfilAdministrador.objects.create(user=self.admin, restaurante=self.tenant)

        self.plato = Plato.all_objects.create(
            restaurante=self.tenant, nombre="Bao zi", valor=Decimal("2500.00")
        )
        self.plato_otro = Plato.all_objects.create(
            restaurante=self.otro, nombre="Café ajeno", valor=Decimal("1500.00")
        )

        self.client.force_login(self.admin)
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["active_tenant_slug"] = self.tenant.slug
        session.save()

    # --------------------------------------------------------------- helpers
    def crear_orden(self, tenant=None, **kwargs):
        tenant = tenant or self.tenant
        campos = {
            "restaurante": tenant,
            "cliente": "Juan Pérez",
            "canal_venta": Orden.CANAL_WHATSAPP,
            "estado": Orden.ESTADO_EN_CURSO,
            "order_id_externo": "ORD-261216-X9Z8",
            "telefono_cliente": "+56912345678",
        }
        campos.update(kwargs)
        if "order_id_externo" not in kwargs:
            seq = Orden.all_objects.count() + 1
            campos["order_id_externo"] = f"ORD-261216-X9Z8-{seq}"
        orden = Orden.all_objects.create(**campos)
        return orden

    def agregar_item(self, orden, nombre_notas="sin cebolla"):
        plato = self.plato if orden.restaurante_id == self.tenant.id else self.plato_otro
        OrdenItem.all_objects.create(
            restaurante=orden.restaurante,
            orden=orden,
            plato=plato,
            cantidad=1,
            precio_unitario=plato.valor,
            notas=nombre_notas,
        )
        orden.monto_total = plato.valor * 1
        orden.save(update_fields=["monto_total"])
        return orden

    def url_marcar(self, orden):
        return f"/r/{self.tenant.slug}/ordenes/{orden.id}/marcar-impresa/"

    def url_pendientes(self):
        return f"/r/{self.tenant.slug}/api/whatsapp/pendientes-impresion/"


class MarcarComandaImpresaTests(_BaseKdsPrint):
    def test_setea_timestamp_y_es_idempotente(self):
        orden = self.crear_orden()
        self.assertIsNone(orden.comanda_impresa_en)

        res = self.client.post(self.url_marcar(orden))
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["orden_id"], orden.id)
        self.assertTrue(data["comanda_impresa_en"])

        orden.refresh_from_db()
        primera = orden.comanda_impresa_en
        self.assertIsNotNone(primera)

        res2 = self.client.post(self.url_marcar(orden))
        self.assertEqual(res2.status_code, 200)
        orden.refresh_from_db()
        self.assertEqual(orden.comanda_impresa_en, primera)

    def test_cross_tenant_responde_404(self):
        orden_ajena = self.crear_orden(tenant=self.otro)
        res = self.client.post(self.url_marcar(orden_ajena))
        self.assertEqual(res.status_code, 404)
        orden_ajena.refresh_from_db()
        self.assertIsNone(orden_ajena.comanda_impresa_en)

    def test_requiere_sesion_de_restaurante(self):
        orden = self.crear_orden()
        self.client.logout()
        res = self.client.post(self.url_marcar(orden))
        self.assertIn(res.status_code, (302, 401))

    def test_rechaza_get(self):
        orden = self.crear_orden()
        res = self.client.get(self.url_marcar(orden))
        self.assertEqual(res.status_code, 405)


class ApiPendientesImpresionTests(_BaseKdsPrint):
    def test_solo_devuelve_pendientes_whatsapp_del_tenant(self):
        pendiente = self.crear_orden(cliente="Pendiente WSP")
        self.agregar_item(pendiente)

        # Excluidas: ya impresa, completada, canal local, otro tenant.
        self.crear_orden(cliente="Ya impresa", comanda_impresa_en="2026-12-16T10:00:00Z")
        self.crear_orden(cliente="Completada", estado=Orden.ESTADO_COMPLETADA)
        self.crear_orden(cliente="Local", canal_venta=Orden.CANAL_LOCAL)
        self.crear_orden(tenant=self.otro, cliente="Otro tenant")

        res = self.client.get(self.url_pendientes())
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.content)
        self.assertEqual(data["count"], 1)
        self.assertEqual(len(data["ordenes"]), 1)
        item = data["ordenes"][0]
        self.assertEqual(item["id"], pendiente.id)
        self.assertIn("ORD-261216-X9Z8", item["order_id_externo"])
        self.assertEqual(item["telefono_cliente"], "+56912345678")
        self.assertEqual(item["monto_total"], "2500.00")

    def test_requiere_sesion(self):
        self.client.logout()
        res = self.client.get(self.url_pendientes())
        self.assertIn(res.status_code, (302, 401))


class TicketHtmlNotasTests(_BaseKdsPrint):
    def test_ticket_incluye_notas_en_negrita_folio_y_telefono(self):
        orden = self.crear_orden()
        self.agregar_item(orden, nombre_notas="sin cebolla")

        res = self.client.get(f"/r/{self.tenant.slug}/pedidos/{orden.id}/ticket/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        self.assertIn("<strong>* sin cebolla</strong>", html)
        self.assertIn("ORD-261216-X9Z8", html)
        self.assertIn("+56912345678", html)


class KdsBoardRenderTests(_BaseKdsPrint):
    def test_kds_muestra_badge_notas_folio_y_cambia_la_firma(self):
        orden = self.crear_orden()
        self.agregar_item(orden, nombre_notas="extra palta")

        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        self.assertIn("SIN IMPRIMIR", html)
        self.assertIn("extra palta", html)
        self.assertIn("ORD-261216-X9Z8", html)
        self.assertIn("+56912345678", html)

        sig_antes = res.context["kds_sig"]

        self.client.post(self.url_marcar(orden))

        res2 = self.client.get(f"/r/{self.tenant.slug}/kds/")
        self.assertEqual(res2.status_code, 200)
        sig_despues = res2.context["kds_sig"]
        self.assertNotEqual(sig_antes, sig_despues)
        self.assertIn("IMPRESA", res2.content.decode("utf-8"))


class KdsFooterLayoutTests(_BaseKdsPrint):
    """El CTA grande de impresión no debe convivir en la fila de acciones."""

    def test_whatsapp_sin_imprimir_renderiza_cta_full_width_separado(self):
        orden = self.crear_orden(canal_venta=Orden.CANAL_WHATSAPP)
        self.agregar_item(orden)

        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        # El botón grande de impresión va en su propio bloque full-width.
        self.assertIn("w-full inline-flex items-center justify-center", html)
        # No debe duplicarse el botón de impresora en la fila de acciones.
        self.assertEqual(html.count('class="btn-imprimir-kds'), 1)
        # Contenedor flex-col para apilar CTA y fila de acciones.
        self.assertIn("flex flex-col gap-2", html)
        # El botón Completar sigue presente y fuera del bloque del CTA.
        idx_cta = html.index('class="btn-imprimir-kds')
        idx_completar = html.index('btn-confirmar-kds')
        self.assertLess(idx_cta, idx_completar)

    def test_orden_regular_conserva_fila_compacta_de_acciones(self):
        orden = self.crear_orden(canal_venta=Orden.CANAL_LOCAL)
        self.agregar_item(orden)

        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        html = res.content.decode("utf-8")

        self.assertIn('class="btn-imprimir-kds', html)
        self.assertNotIn("w-full inline-flex items-center justify-center", html)
        self.assertIn("shrink-0", html)


class AlertaGlobalWhatsAppTests(_BaseKdsPrint):
    """La alerta global debe activarse también en sesiones Nivel 1 (sin user)."""

    def _sesion_nivel1(self):
        self.client.logout()
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["active_tenant_slug"] = self.tenant.slug
        session.save()

    def test_sesion_nivel_anonima_recibe_badge_y_poller(self):
        self._sesion_nivel1()

        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        self.assertIn('id="wsp-badge-nav"', html)
        self.assertIn("api/whatsapp/pendientes-impresion/", html)
        # Sin seedDone (ya no se tragan los pedidos de la primera carga).
        self.assertNotIn("seedDone", html)
        # Sin utilidades arbitrarias que no existen en el CSS precompilado.
        self.assertNotIn("z-[9999]", html)
        # El popup usa estilos inline inmunes al bundle precompilado.
        self.assertIn("z-index:99999", html)
        self.assertIn("translateX(-10px)", html)
        # Polling cada 4s, inmediato si el DOM ya está listo.
        self.assertIn("setInterval(refrescar, 4000)", html)
        self.assertIn('document.readyState === "loading"', html)


class KdsPrintSamePageTests(_BaseKdsPrint):
    """El boton 'Imprimir comanda' del KDS imprime en la misma pagina.

    Regresion: al pulsar el boton se abria una nueva pestana (window.open)
    sacando al operador del KDS. La cascada debe ser: Puente Local ->
    WebUSB/Web Serial -> iframe silencioso oculto, siempre sin abrir gaveta.
    """

    def test_kds_board_no_abre_nueva_pestana(self):
        orden = self.crear_orden(canal_venta=Orden.CANAL_WHATSAPP)
        self.agregar_item(orden)

        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        html = res.content.decode("utf-8")

        self.assertNotIn("window.open(", html)
        self.assertNotIn("_blank", html)
        self.assertIn('class="btn-imprimir-kds', html)
        self.assertIn('data-url-datos="', html)
        self.assertIn('data-url-marcar="', html)
        self.assertIn('data-url-fallback="', html)

    def test_base_html_delega_click_y_no_usa_window_open_en_kds(self):
        res = self.client.get(f"/r/{self.tenant.slug}/kds/")
        html = res.content.decode("utf-8")

        # Delegacion global del click sobre las tarjetas HTMX-swapeadas.
        self.assertIn("closest(\".btn-imprimir-kds\")", html)
        self.assertIn("ev.preventDefault()", html)

        # El flujo KDS reutiliza el dispatcher unico y el iframe oculto.
        self.assertIn("await this.printOrderDirectly(ordenId, opciones)", html)
        self.assertIn("fallbackHtmlUrl: fallbackHtmlUrl || null", html)
        self.assertIn("openDrawer: false", html)
        self.assertIn("printViaSilentIframe(ordenId, formato, ticketBaseUrl)", html)
        self.assertIn("async fetchOrdenData(ordenId, datosUrl = null)", html)

        # Nunca abrir pestana en el flujo de impresion de comanda.
        self.assertNotIn("window.open(fallbackHtmlUrl", html)
        self.assertNotIn("ticket abierto en nueva pestaña", html)
        self.assertNotIn("noopener,noreferrer", html)
