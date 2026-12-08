"""
Tests de la Fase 3: servicio de dominio de Uber Eats Marketplace.

Todo se ejecuta contra un `UberEatsClient` falso inyectado por `client_factory`
(o por el parámetro `client`), de modo que ninguna prueba toca la red. Se cubre:

1. Webhooks: firma HMAC (global y Fernet por tenant), replay idempotente,
   errores reintentables, tienda inactiva y despacho por `event_type`.
2. Ingesta: parseo del contrato Order Fulfillment 1.0.0 (`carts[].items[]`,
   `quantity.amount`, `payment.payment_detail.price_breakdown[].amount_e5`),
   resolución de SKU por `PlatoPrecioCanal`, regla del turno de caja abierto y
   auto-aceptación con descuento de inventario.
3. Ciclo de vida: aceptar / rechazar / lista / cancelar con guardrails
   cross-tenant.
4. Recuperación por polling y sincronización online/offline con el turno.
"""

import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from Menu.models import (
    Cajero,
    Insumo,
    IntegracionUberEats,
    MovimientoStock,
    Orden,
    OrdenItem,
    Plato,
    PlatoPrecioCanal,
    RecetaItem,
    Restaurante,
    TurnoCaja,
    UberEatsWebhookEvent,
)
from Menu.services import uber_eats_service as svc
from Menu.services.uber_eats_client import UberEatsAPIError, UberEatsConfigError
from Menu.tenant_context import get_current_tenant, set_current_tenant

WEBHOOK_SECRET = 'webhook-global-secret'


# ==============================================================================
# Dobles de prueba
# ==============================================================================
class FakeUberClient:
    """Cliente Uber Eats falso: registra cada llamada y permite inyectar errores."""

    def __init__(self, order_payload=None, orders_payload=None):
        self.order_payload = order_payload or {}
        self.orders_payload = orders_payload or {'orders': []}
        self.calls = []
        self.get_order_error = None
        self.accept_error = None
        self.deny_error = None
        self.ready_error = None
        self.cancel_error = None
        self.list_error = None

    # -- Order Suite ---------------------------------------------------
    def get_order(self, order_id, expand='carts,payment,deliveries', resource_href=None):
        self.calls.append(('get_order', order_id, expand, resource_href))
        if self.get_order_error is not None:
            raise self.get_order_error
        return self.order_payload

    def list_orders(self, store_id, states=None, expand='carts,payment,deliveries', **kwargs):
        self.calls.append(('list_orders', store_id, tuple(states or ()), expand))
        if self.list_error is not None:
            raise self.list_error
        return self.orders_payload

    def accept_order(self, order_id, **kwargs):
        self.calls.append(('accept_order', order_id, kwargs))
        if self.accept_error is not None:
            raise self.accept_error
        return {'order_id': order_id, 'state': 'ACCEPTED'}

    def deny_order(self, order_id, reason_type='OTHER', info='', **kwargs):
        self.calls.append(('deny_order', order_id, reason_type, info))
        if self.deny_error is not None:
            raise self.deny_error
        return {'order_id': order_id, 'state': 'DENIED'}

    def cancel_order(self, order_id, reason_type='OTHER', info='', **kwargs):
        self.calls.append(('cancel_order', order_id, reason_type, info))
        if self.cancel_error is not None:
            raise self.cancel_error
        return {'order_id': order_id, 'state': 'CANCELED'}

    def mark_order_ready(self, order_id):
        self.calls.append(('mark_order_ready', order_id))
        if self.ready_error is not None:
            raise self.ready_error
        return {'order_id': order_id, 'state': 'READY'}

    # -- Store Suite ---------------------------------------------------
    def get_store_status(self, store_id):
        self.calls.append(('get_store_status', store_id))
        return {'status': 'ONLINE'}

    def set_store_status(self, store_id, status, reason='', is_offline_until=None):
        self.calls.append(('set_store_status', store_id, status, reason, is_offline_until))
        return {'status': status}

    # -- Utilidades ----------------------------------------------------
    def called(self, name):
        return [c for c in self.calls if c[0] == name]

    def count(self, name):
        return len(self.called(name))


def firmar(body: bytes, secret: str) -> str:
    """Calcula el header `X-Uber-Signature` (HMAC-SHA256 hex) del cuerpo."""
    return hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()


# ==============================================================================
# Payloads de referencia
# ==============================================================================
def payload_orden_uber(uber_order_id='UBER-ORDER-000123', store_id='store-mainch-01'):
    """Orden con el contrato Order Fulfillment API 1.0.0 (montos en `amount_e5`)."""
    return {
        'order': {
            'id': uber_order_id,
            'display_id': 'A1B2C',
            'state': 'OFFERED',
            'store': {'id': store_id, 'name': 'Mainch Central'},
            'customers': [
                {'name': {'display_name': 'Ana Pérez', 'first_name': 'Ana'}}
            ],
            'carts': [
                {
                    'id': 'cart-1',
                    'items': [
                        {
                            'id': 'ci-1',
                            'title': 'Hamburguesa Clásica',
                            'external_data': 'SKU-BURGER-01',
                            'quantity': {'amount': 2},
                            'selected_modifier_groups': [
                                {
                                    'title': 'Extras',
                                    'selected_items': [{'title': 'Tocino'}, {'title': 'Cheddar'}],
                                }
                            ],
                            'customer_request': {
                                'special_instructions': 'Sin cebolla',
                            },
                        },
                        {
                            'id': 'ci-2',
                            'title': 'Papas Fritas',
                            'external_data': 'PLATO-2',
                            'quantity': {'amount': 1},
                        },
                    ],
                }
            ],
            'payment': {
                'payment_detail': {
                    'price_breakdown': [
                        {'cart_item_id': 'ci-1', 'gross': {'amount_e5': 2500000}, 'net': {'amount_e5': 2200000}},
                        {'cart_item_id': 'ci-2', 'gross': {'amount_e5': 300000}, 'net': {'amount_e5': 280000}},
                    ]
                }
            },
            'deliveries': [
                {'id': 'del-1', 'state': 'PENDING', 'courier': {'name': 'Repartidor Uno'}}
            ],
        }
    }


def webhook_body(
    event_id='evt-001',
    event_type='orders.notification',
    store_id='store-mainch-01',
    resource_id='UBER-ORDER-000123',
    status=None,
    resource_href='/v1/delivery/order/UBER-ORDER-000123?expand=carts',
):
    payload = {
        'event_id': event_id,
        'event_type': event_type,
        'resource_href': resource_href,
        'meta': {'user_id': store_id, 'resource_id': resource_id},
    }
    if status is not None:
        payload['meta']['status'] = status
    return json.dumps(payload).encode('utf-8')


# ==============================================================================
# Base de pruebas
# ==============================================================================
class UberEatsServiceTestBase(TestCase):
    """Dos tenants completos (integración, catálogo, cajero y turno) por prueba."""

    def setUp(self):
        self.tenant_a = Restaurante.objects.create(
            nombre='Mainch Central', slug='mainch-central', activo=True, modulo_delivery=True
        )
        self.tenant_b = Restaurante.objects.create(
            nombre='Smash Express', slug='smash-express', activo=True, modulo_delivery=True
        )

        self.integracion_a = IntegracionUberEats.all_objects.create(
            restaurante=self.tenant_a,
            uber_store_id='store-mainch-01',
            activa=True,
            auto_aceptar_ordenes=False,
            sincronizar_estado_con_turno=True,
        )
        self.integracion_b = IntegracionUberEats.all_objects.create(
            restaurante=self.tenant_b,
            uber_store_id='store-smash-02',
            activa=True,
            auto_aceptar_ordenes=False,
            sincronizar_estado_con_turno=True,
        )

        self.cajero_a = Cajero.objects.create(
            restaurante=self.tenant_a, nombre='Cajera Ana', pin_hash='x' * 32
        )
        self.cajero_b = Cajero.objects.create(
            restaurante=self.tenant_b, nombre='Cajero Beto', pin_hash='y' * 32
        )
        self.turno_a = TurnoCaja.objects.create(
            restaurante=self.tenant_a,
            cajero=self.cajero_a,
            estado=TurnoCaja.ESTADO_ABIERTO,
            monto_inicial=Decimal('10000.00'),
        )
        self.turno_b = TurnoCaja.objects.create(
            restaurante=self.tenant_b,
            cajero=self.cajero_b,
            estado=TurnoCaja.ESTADO_ABIERTO,
            monto_inicial=Decimal('5000.00'),
        )

        self.plato_burger = Plato.objects.create(
            restaurante=self.tenant_a, nombre='Hamburguesa Clásica', valor=Decimal('9000.00')
        )
        self.plato_papas = Plato.objects.create(
            restaurante=self.tenant_a, nombre='Papas Fritas', valor=Decimal('2500.00')
        )
        PlatoPrecioCanal.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_burger,
            canal=Orden.CANAL_UBER_EATS,
            sku_externo='SKU-BURGER-01',
            precio=Decimal('11500.00'),
        )

        self.insumo_pan = Insumo.objects.create(
            restaurante=self.tenant_a,
            nombre='Pan brioche',
            unidad_medida=Insumo.UNIDAD_UN,
            stock_actual=Decimal('50.000'),
            stock_minimo=Decimal('5.000'),
            costo_unitario=Decimal('500.00'),
        )
        RecetaItem.objects.create(
            restaurante=self.tenant_a,
            plato=self.plato_burger,
            insumo=self.insumo_pan,
            cantidad=Decimal('1.000'),
        )

    def tearDown(self):
        set_current_tenant(None)

    # -- helpers -------------------------------------------------------
    def pedir_webhook(self, body, secret=WEBHOOK_SECRET, client=None):
        factory = (lambda integracion: client) if client is not None else None
        return svc.procesar_webhook_uber_eats(body, firmar(body, secret), client_factory=factory)

    def aceptar(self, orden, restaurante=None, client=None, **kwargs):
        return svc.aceptar_orden_uber(
            orden, restaurante or self.tenant_a, client=client, **kwargs
        )


# ==============================================================================
# Webhooks
# ==============================================================================
@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class WebhookFirmaTests(UberEatsServiceTestBase):
    """La firma HMAC se valida antes de confiar en cualquier dato del cuerpo."""

    def test_firma_invalida_devuelve_401_sin_escribir_en_base(self):
        body = webhook_body()
        resultado = svc.procesar_webhook_uber_eats(body, 'firma-forjada')

        self.assertEqual(resultado['http_status'], 401)
        self.assertEqual(resultado['action'], 'invalid_signature')
        self.assertEqual(UberEatsWebhookEvent.all_objects.count(), 0)
        self.assertEqual(Orden.all_objects.count(), 0)

    def test_firma_ausente_devuelve_401(self):
        body = webhook_body()
        resultado = svc.procesar_webhook_uber_eats(body, '')
        self.assertEqual(resultado['http_status'], 401)
        self.assertEqual(UberEatsWebhookEvent.all_objects.count(), 0)

    def test_json_invalido_con_firma_valida_devuelve_400(self):
        body = b'{no-es-json'
        resultado = svc.procesar_webhook_uber_eats(body, firmar(body, WEBHOOK_SECRET))
        self.assertEqual(resultado['http_status'], 400)
        self.assertEqual(resultado['action'], 'invalid_json')

    def test_tienda_no_registrada_se_ignora_sin_escribir(self):
        client = FakeUberClient()
        body = webhook_body(store_id='store-desconocido')
        resultado = self.pedir_webhook(body, client=client)

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'ignored_inactive_store')
        self.assertEqual(client.calls, [])
        self.assertEqual(UberEatsWebhookEvent.all_objects.count(), 0)

    def test_integracion_inactiva_se_ignora(self):
        self.integracion_a.activa = False
        self.integracion_a.save(update_fields=['activa'])

        resultado = self.pedir_webhook(webhook_body(), client=FakeUberClient())
        self.assertEqual(resultado['action'], 'ignored_inactive_store')

    def test_restaurante_sin_modulo_delivery_se_ignora(self):
        Restaurante.objects.filter(pk=self.tenant_a.pk).update(modulo_delivery=False)

        resultado = self.pedir_webhook(webhook_body(), client=FakeUberClient())
        self.assertEqual(resultado['action'], 'ignored_inactive_store')

    def test_contexto_de_tenant_se_restaura_tras_el_webhook(self):
        set_current_tenant(self.tenant_b)
        try:
            self.pedir_webhook(webhook_body(), client=FakeUberClient(payload_orden_uber()))
            self.assertEqual(get_current_tenant(), self.tenant_b)
        finally:
            set_current_tenant(None)

    def test_event_id_de_otro_tenant_no_se_toca_ni_crea_orden(self):
        """P2: un `event_id` ya reclamado por otro tenant es intocable."""
        evento_b = UberEatsWebhookEvent.all_objects.create(
            restaurante=self.tenant_b,
            event_id='evt-owned-by-b',
            event_type='orders.notification',
            resource_id='UBER-B-OWNED',
            uber_store_id='store-smash-02',
            payload={'meta': {'resource_id': 'UBER-B-OWNED'}},
            estado=UberEatsWebhookEvent.ESTADO_ERROR,
            error_detalle='fallo previo del tenant B',
        )
        snapshot = {
            'restaurante_id': evento_b.restaurante_id,
            'event_type': evento_b.event_type,
            'resource_id': evento_b.resource_id,
            'uber_store_id': evento_b.uber_store_id,
            'estado': evento_b.estado,
            'error_detalle': evento_b.error_detalle,
            'payload': evento_b.payload,
            'procesado_en': evento_b.procesado_en,
        }

        client = FakeUberClient(payload_orden_uber())
        body = webhook_body(event_id='evt-owned-by-b', store_id='store-mainch-01')
        resultado = self.pedir_webhook(body, client=client)

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'cross_tenant_event_conflict')
        self.assertIsNone(resultado['orden_id'])
        self.assertEqual(resultado['event_id'], 'evt-owned-by-b')

        # El tenant A no creó ninguna orden ni llamó a Uber.
        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant_a).count(), 0)
        self.assertEqual(client.count('get_order'), 0)
        self.assertEqual(
            UberEatsWebhookEvent.all_objects.filter(event_id='evt-owned-by-b').count(), 1
        )

        # El evento del tenant B quedó exactamente igual.
        recargado = UberEatsWebhookEvent.all_objects.get(pk=evento_b.pk)
        self.assertEqual(recargado.restaurante_id, snapshot['restaurante_id'])
        self.assertEqual(recargado.event_type, snapshot['event_type'])
        self.assertEqual(recargado.resource_id, snapshot['resource_id'])
        self.assertEqual(recargado.uber_store_id, snapshot['uber_store_id'])
        self.assertEqual(recargado.estado, UberEatsWebhookEvent.ESTADO_ERROR)
        self.assertEqual(recargado.error_detalle, snapshot['error_detalle'])
        self.assertEqual(recargado.payload, snapshot['payload'])
        self.assertEqual(recargado.procesado_en, snapshot['procesado_en'])

    def test_event_id_propio_del_tenant_sigue_siendo_idempotente(self):
        """El guard cross-tenant no rompe el replay legítimo del mismo tenant."""
        client = FakeUberClient(payload_orden_uber())
        primero = self.pedir_webhook(webhook_body(), client=client)
        segundo = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(primero['action'], 'order_ingested')
        self.assertEqual(segundo['action'], 'duplicate_event')
        self.assertEqual(Orden.all_objects.filter(restaurante=self.tenant_a).count(), 1)


@override_settings(UBER_EATS_WEBHOOK_SECRET='', UBER_EATS_CLIENT_SECRET='')
class WebhookSecretoPorTenantTests(UberEatsServiceTestBase):
    """Sin secreto global se usa el `client_secret` Fernet del tenant."""

    def setUp(self):
        super().setUp()
        self.integracion_a.set_credenciales(
            {'client_id': 'cid-a', 'client_secret': 'secreto-fernet-tenant-a'}
        )
        self.integracion_a.save()

    def test_firma_con_secreto_fernet_del_tenant_es_aceptada(self):
        client = FakeUberClient(payload_orden_uber())
        body = webhook_body()
        resultado = svc.procesar_webhook_uber_eats(
            body,
            firmar(body, 'secreto-fernet-tenant-a'),
            client_factory=lambda integracion: client,
        )

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'order_ingested')
        self.assertEqual(client.count('get_order'), 1)

    def test_firma_de_otro_tenant_es_rechazada(self):
        self.integracion_b.set_credenciales(
            {'client_id': 'cid-b', 'client_secret': 'secreto-fernet-tenant-b'}
        )
        self.integracion_b.save()

        body = webhook_body(store_id='store-mainch-01')
        resultado = svc.procesar_webhook_uber_eats(
            body, firmar(body, 'secreto-fernet-tenant-b')
        )

        self.assertEqual(resultado['http_status'], 401)
        self.assertEqual(UberEatsWebhookEvent.all_objects.count(), 0)


@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class IngestaOrdenTests(UberEatsServiceTestBase):
    """Ingesta de la orden Uber al POS con precios `Decimal` exactos."""

    def test_webhook_orders_notification_ingesta_orden_completa(self):
        client = FakeUberClient(payload_orden_uber())
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'order_ingested')

        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        self.assertEqual(orden.restaurante_id, self.tenant_a.id)
        self.assertEqual(orden.canal_venta, Orden.CANAL_UBER_EATS)
        self.assertEqual(orden.tipo_servicio, 'delivery')
        self.assertEqual(orden.order_id_externo, 'UBER-ORDER-000123')
        self.assertEqual(orden.uber_display_id, 'A1B2C')
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_OFFERED)
        self.assertEqual(orden.cliente, 'Ana Pérez')
        self.assertEqual(orden.turno_id, self.turno_a.id)
        self.assertEqual(orden.cajero_id, self.cajero_a.id)
        self.assertEqual(orden.tipo_pago, 'Transferencia')
        # 2 x 12.50 + 1 x 3.00 = 28.00 (amount_e5 bruto / cantidad)
        self.assertEqual(orden.monto_total, Decimal('28.00'))

        items = list(orden.items.all().order_by('id'))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].plato_id, self.plato_burger.id)
        self.assertEqual(items[0].cantidad, 2)
        self.assertEqual(items[0].precio_unitario, Decimal('12.50'))
        self.assertEqual(items[1].plato_id, self.plato_papas.id)
        self.assertEqual(items[1].precio_unitario, Decimal('3.00'))

        metadata = orden.uber_metadata
        self.assertEqual(metadata['uber_order_id'], 'UBER-ORDER-000123')
        self.assertEqual(metadata['items'][0]['sku'], 'SKU-BURGER-01')
        self.assertEqual(
            metadata['items'][0]['modificadores'][0]['opciones'], ['Tocino', 'Cheddar']
        )
        self.assertEqual(metadata['items'][0]['instrucciones'], 'Sin cebolla')

        self.assertIn('Tocino', orden.detalles_entrega)
        self.assertLessEqual(len(orden.detalles_entrega), 255)

        evento = UberEatsWebhookEvent.all_objects.get(event_id='evt-001')
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_PROCESADO)
        self.assertIsNotNone(evento.procesado_en)
        self.assertEqual(evento.restaurante_id, self.tenant_a.id)

        self.integracion_a.refresh_from_db()
        self.assertIsNotNone(self.integracion_a.ultima_sincronizacion)
        # La auto-aceptación está desactivada: no se llama a Uber.
        self.assertEqual(client.count('accept_order'), 0)

    def test_get_order_usa_expand_y_resource_href(self):
        client = FakeUberClient(payload_orden_uber())
        self.pedir_webhook(webhook_body(), client=client)

        llamada = client.called('get_order')[0]
        self.assertEqual(llamada[1], 'UBER-ORDER-000123')
        self.assertEqual(llamada[2], 'carts,payment,deliveries')
        self.assertTrue(llamada[3].startswith('/v1/delivery/order/UBER-ORDER-000123'))

    def test_plato_resuelto_por_id_numerico(self):
        payload = payload_orden_uber()
        item = payload['order']['carts'][0]['items'][1]
        # `PLATO-{id}` no existe como SKU: no resuelve, pero el id externo sí.
        item['external_data'] = f'{self.plato_papas.id}'
        cliente_uber = FakeUberClient(payload)

        resultado = self.pedir_webhook(webhook_body(), client=cliente_uber)
        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        item_papas = orden.items.get(plato=self.plato_papas)
        # Sin mapeo de canal se conserva el precio de Uber (no el del POS).
        self.assertEqual(item_papas.precio_unitario, Decimal('3.00'))

    def test_precio_cae_al_valor_del_plato_sin_amount_e5(self):
        payload = payload_orden_uber()
        payload['order']['payment']['payment_detail']['price_breakdown'] = []
        cliente_uber = FakeUberClient(payload)

        resultado = self.pedir_webhook(webhook_body(), client=cliente_uber)
        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        item_burger = orden.items.get(plato=self.plato_burger)
        self.assertEqual(item_burger.precio_unitario, Decimal('11500.00'))

    def test_payload_legacy_cart_items_es_soportado(self):
        payload = {
            'id': 'LEGACY-1',
            'display_id': 'LEG1',
            'store': {'id': 'store-mainch-01'},
            'eater': {'first_name': 'Juan', 'last_name': 'Soto'},
            'cart': {
                'items': [
                    {
                        'id': 'x1',
                        'title': 'Hamburguesa Clásica',
                        'external_data': 'SKU-BURGER-01',
                        'quantity': 1,
                        'price': {'unit_price': {'amount': 11990, 'currency_code': 'CLP'}},
                    }
                ]
            },
        }
        cliente_uber = FakeUberClient(payload)
        resultado = self.pedir_webhook(webhook_body(resource_id='LEGACY-1'), client=cliente_uber)

        self.assertEqual(resultado['action'], 'order_ingested')
        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        self.assertEqual(orden.cliente, 'Juan Soto')
        self.assertEqual(orden.monto_total, Decimal('11990.00'))

    def test_evento_replay_no_duplica_orden_ni_repite_llamadas(self):
        client = FakeUberClient(payload_orden_uber())
        body = webhook_body()

        primera = self.pedir_webhook(body, client=client)
        segunda = self.pedir_webhook(body, client=client)

        self.assertEqual(primera['http_status'], 200)
        self.assertEqual(segunda['http_status'], 200)
        self.assertEqual(segunda['action'], 'duplicate_event')
        self.assertEqual(Orden.all_objects.count(), 1)
        self.assertEqual(UberEatsWebhookEvent.all_objects.count(), 1)
        self.assertEqual(client.count('get_order'), 1)

    def test_error_503_reintentable_marca_error_y_permite_reintento(self):
        client = FakeUberClient(payload_orden_uber())
        client.get_order_error = UberEatsAPIError('Uber caído', status_code=503)

        body = webhook_body(event_id='evt-retry')
        primero = self.pedir_webhook(body, client=client)

        self.assertEqual(primero['http_status'], 503)
        self.assertEqual(primero['action'], 'retryable_uber_error')
        evento = UberEatsWebhookEvent.all_objects.get(event_id='evt-retry')
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_ERROR)
        self.assertIn('Uber caído', evento.error_detalle)
        self.assertEqual(Orden.all_objects.count(), 0)

        # El mismo event_id se reprocesa (no es terminal) y ahora sí funciona.
        client.get_order_error = None
        segundo = self.pedir_webhook(body, client=client)
        self.assertEqual(segundo['http_status'], 200)
        self.assertEqual(segundo['action'], 'order_ingested')
        self.assertEqual(Orden.all_objects.count(), 1)

        evento.refresh_from_db()
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_PROCESADO)

    def test_error_no_reintentable_no_pide_retry(self):
        client = FakeUberClient(payload_orden_uber())
        client.get_order_error = UberEatsAPIError('orden inexistente', status_code=404)

        resultado = self.pedir_webhook(webhook_body(event_id='evt-404'), client=client)
        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'uber_error')
        self.assertEqual(Orden.all_objects.count(), 0)

    def test_store_id_del_payload_distinto_es_rechazado(self):
        payload = payload_orden_uber(store_id='store-de-otro-tenant')
        cliente_uber = FakeUberClient(payload)

        resultado = self.pedir_webhook(webhook_body(), client=cliente_uber)
        self.assertEqual(resultado['action'], 'ingest_failed')
        self.assertEqual(Orden.all_objects.count(), 0)

    def test_auto_aceptar_acepta_descuenta_stock_y_marca_accepted(self):
        self.integracion_a.auto_aceptar_ordenes = True
        self.integracion_a.save(update_fields=['auto_aceptar_ordenes'])

        client = FakeUberClient(payload_orden_uber())
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['action'], 'order_ingested')
        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_ACCEPTED)
        self.assertTrue(orden.stock_descontado)

        self.assertEqual(client.count('accept_order'), 1)
        aceptacion = client.called('accept_order')[0]
        self.assertEqual(aceptacion[1], 'UBER-ORDER-000123')
        self.assertEqual(aceptacion[2]['accepted_by'], 'POS Auto-Accept')

        movimientos = MovimientoStock.all_objects.filter(
            restaurante=self.tenant_a, orden=orden, tipo=MovimientoStock.TIPO_CONSUMO_ORDEN
        )
        # Una fila de Kardex por insumo, con la demanda agregada de la orden.
        self.assertEqual(movimientos.count(), 1)
        self.assertEqual(sum(m.cantidad for m in movimientos), Decimal('2.000'))

    def test_auto_aceptar_con_error_deja_orden_offered(self):
        self.integracion_a.auto_aceptar_ordenes = True
        self.integracion_a.save(update_fields=['auto_aceptar_ordenes'])

        client = FakeUberClient(payload_orden_uber())
        client.accept_error = UberEatsAPIError('rechazado', status_code=400)
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['action'], 'order_ingested')
        orden = Orden.all_objects.get(pk=resultado['orden_id'])
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_OFFERED)

        self.integracion_a.refresh_from_db()
        self.assertIn('Auto-aceptación fallida', self.integracion_a.ultimo_error)


@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class ReglaTurnoDeCajaTests(UberEatsServiceTestBase):
    """Ninguna orden puede nacer sin un `TurnoCaja` abierto en el mismo restaurante."""

    def test_sin_turno_abierto_rechaza_en_uber_y_no_crea_orden(self):
        TurnoCaja.objects.filter(
            restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
        ).update(estado=TurnoCaja.ESTADO_CERRADO)

        client = FakeUberClient(payload_orden_uber())
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'ingest_failed')
        self.assertEqual(Orden.all_objects.count(), 0)

        rechazos = client.called('deny_order')
        self.assertEqual(len(rechazos), 1)
        self.assertEqual(rechazos[0][1], 'UBER-ORDER-000123')
        self.assertEqual(rechazos[0][2], 'STORE_CLOSED')
        self.assertIn('Sin turno de caja abierto en POS', rechazos[0][3])

        evento = UberEatsWebhookEvent.all_objects.get(event_id='evt-001')
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_ERROR)
        self.assertIn('turno de caja', evento.error_detalle)

        self.integracion_a.refresh_from_db()
        self.assertIn('Sin turno de caja abierto', self.integracion_a.ultimo_error)

    def test_turno_abierto_de_otro_restaurante_no_habilita_la_orden(self):
        # Solo el tenant B conserva un turno abierto.
        TurnoCaja.objects.filter(
            restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
        ).update(estado=TurnoCaja.ESTADO_CERRADO)

        client = FakeUberClient(payload_orden_uber())
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['action'], 'ingest_failed')
        self.assertEqual(Orden.all_objects.count(), 0)
        self.assertEqual(client.count('deny_order'), 1)

    def test_deny_fallido_no_propaga_excepcion(self):
        TurnoCaja.objects.filter(
            restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
        ).update(estado=TurnoCaja.ESTADO_CERRADO)

        client = FakeUberClient(payload_orden_uber())
        client.deny_error = UberEatsAPIError('Uber caído', status_code=503)
        resultado = self.pedir_webhook(webhook_body(), client=client)

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(Orden.all_objects.count(), 0)


@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class WebhookCicloDeVidaTests(UberEatsServiceTestBase):
    """Eventos de cancelación/falla y estado de tienda."""

    def _crear_orden_uber(self, restaurante=None, order_id='UBER-ORDER-000123'):
        restaurante = restaurante or self.tenant_a
        return Orden.all_objects.create(
            restaurante=restaurante,
            cliente='Cliente Uber',
            canal_venta=Orden.CANAL_UBER_EATS,
            tipo_servicio='delivery',
            order_id_externo=order_id,
            uber_order_state=Orden.UBER_STATE_ACCEPTED,
            turno=self.turno_a if restaurante == self.tenant_a else self.turno_b,
        )

    def test_orders_cancel_elimina_orden_local(self):
        orden = self._crear_orden_uber()
        resultado = self.pedir_webhook(
            webhook_body(event_id='evt-cancel', event_type='orders.cancel'),
            client=FakeUberClient(),
        )

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'order_canceled')
        self.assertEqual(resultado['orden_id'], orden.id)

        orden.refresh_from_db()
        self.assertEqual(orden.estado, Orden.ESTADO_ELIMINADA)
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_CANCELED)

        evento = UberEatsWebhookEvent.all_objects.get(event_id='evt-cancel')
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_PROCESADO)

    def test_orders_failure_marca_orden_fallida(self):
        orden = self._crear_orden_uber()
        resultado = self.pedir_webhook(
            webhook_body(event_id='evt-fail', event_type='orders.failure'),
            client=FakeUberClient(),
        )

        self.assertEqual(resultado['action'], 'order_failed')
        orden.refresh_from_db()
        self.assertEqual(orden.estado, Orden.ESTADO_ELIMINADA)
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_FAILED)

    def test_cancelacion_solo_afecta_ordenes_del_tenant(self):
        orden_b = self._crear_orden_uber(restaurante=self.tenant_b, order_id='UBER-ORDER-000123')

        self.pedir_webhook(
            webhook_body(event_id='evt-cancel-2', event_type='orders.cancel'),
            client=FakeUberClient(),
        )

        orden_b.refresh_from_db()
        self.assertEqual(orden_b.estado, Orden.ESTADO_EN_CURSO)
        self.assertEqual(orden_b.uber_order_state, Orden.UBER_STATE_ACCEPTED)

    def test_cancelacion_sin_orden_local_no_falla(self):
        resultado = self.pedir_webhook(
            webhook_body(event_id='evt-cancel-3', event_type='orders.cancel'),
            client=FakeUberClient(),
        )
        self.assertEqual(resultado['http_status'], 200)
        self.assertIsNone(resultado['orden_id'])

    def test_store_status_changed_actualiza_integracion(self):
        resultado = self.pedir_webhook(
            webhook_body(
                event_id='evt-store', event_type='store.status.changed', status='offline'
            ),
            client=FakeUberClient(),
        )

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'store_status_updated')
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')
        self.assertIsNotNone(self.integracion_a.ultima_sincronizacion)

    def test_store_status_online_desde_meta(self):
        self.integracion_a.estado_tienda_uber = 'OFFLINE'
        self.integracion_a.save(update_fields=['estado_tienda_uber'])

        self.pedir_webhook(
            webhook_body(event_id='evt-store-2', event_type='store.status.changed', status='ONLINE'),
            client=FakeUberClient(),
        )
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

    def test_event_type_desconocido_se_marca_ignorado(self):
        resultado = self.pedir_webhook(
            webhook_body(event_id='evt-raro', event_type='store.menu.changed'),
            client=FakeUberClient(),
        )

        self.assertEqual(resultado['http_status'], 200)
        self.assertEqual(resultado['action'], 'ignored_event_type')
        evento = UberEatsWebhookEvent.all_objects.get(event_id='evt-raro')
        self.assertEqual(evento.estado, UberEatsWebhookEvent.ESTADO_IGNORADO)

    def test_replay_de_evento_ignorado_es_idempotente(self):
        body = webhook_body(event_id='evt-raro-2', event_type='store.menu.changed')
        self.pedir_webhook(body, client=FakeUberClient())
        resultado = self.pedir_webhook(body, client=FakeUberClient())
        self.assertEqual(resultado['action'], 'duplicate_event')


# ==============================================================================
# Ciclo de vida manual
# ==============================================================================
@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class CicloDeVidaManualTests(UberEatsServiceTestBase):
    """Operaciones disparadas por el POS sobre una orden ya ingestada."""

    def setUp(self):
        super().setUp()
        self.orden_a = Orden.all_objects.create(
            restaurante=self.tenant_a,
            cliente='Ana Pérez',
            canal_venta=Orden.CANAL_UBER_EATS,
            tipo_servicio='delivery',
            order_id_externo='UBER-A-1',
            uber_order_state=Orden.UBER_STATE_OFFERED,
            turno=self.turno_a,
            cajero=self.cajero_a,
        )
        OrdenItem.objects.create(
            restaurante=self.tenant_a,
            orden=self.orden_a,
            plato=self.plato_burger,
            cantidad=2,
            precio_unitario=Decimal('11500.00'),
        )
        self.orden_b = Orden.all_objects.create(
            restaurante=self.tenant_b,
            cliente='Cliente B',
            canal_venta=Orden.CANAL_UBER_EATS,
            tipo_servicio='delivery',
            order_id_externo='UBER-B-1',
            uber_order_state=Orden.UBER_STATE_OFFERED,
            turno=self.turno_b,
            cajero=self.cajero_b,
        )

    def test_aceptar_orden_descuenta_stock(self):
        client = FakeUberClient()
        orden = svc.aceptar_orden_uber(
            self.orden_a, self.tenant_a, accepted_by='Cajera Ana', client=client
        )

        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_ACCEPTED)
        self.assertTrue(orden.stock_descontado)
        self.assertEqual(client.count('accept_order'), 1)

        movimientos = MovimientoStock.all_objects.filter(
            restaurante=self.tenant_a,
            orden=self.orden_a,
            tipo=MovimientoStock.TIPO_CONSUMO_ORDEN,
        )
        self.assertEqual(sum(m.cantidad for m in movimientos), Decimal('2.000'))

    def test_aceptar_orden_es_idempotente_en_inventario(self):
        client = FakeUberClient()
        svc.aceptar_orden_uber(self.orden_a, self.tenant_a, client=client)
        svc.aceptar_orden_uber(self.orden_a, self.tenant_a, client=client)

        self.assertEqual(
            MovimientoStock.all_objects.filter(
                restaurante=self.tenant_a, tipo=MovimientoStock.TIPO_CONSUMO_ORDEN
            ).count(),
            1,
        )

    def test_aceptar_orden_cross_tenant_lanza_permission_error(self):
        with self.assertRaises(PermissionError):
            svc.aceptar_orden_uber(self.orden_b, self.tenant_a, client=FakeUberClient())

        self.orden_b.refresh_from_db()
        self.assertEqual(self.orden_b.uber_order_state, Orden.UBER_STATE_OFFERED)

    def test_aceptar_orden_de_otro_canal_lanza_value_error(self):
        orden_local = Orden.all_objects.create(
            restaurante=self.tenant_a,
            cliente='Mostrador',
            canal_venta=Orden.CANAL_LOCAL,
            turno=self.turno_a,
            cajero=self.cajero_a,
        )
        with self.assertRaises(ValueError):
            svc.aceptar_orden_uber(orden_local, self.tenant_a, client=FakeUberClient())

    def test_rechazar_orden_deja_eliminada_y_denied(self):
        client = FakeUberClient()
        orden = svc.rechazar_orden_uber(
            self.orden_a, self.tenant_a, reason_type='ITEM_ISSUE', info='Sin insumos', client=client
        )

        self.assertEqual(orden.estado, Orden.ESTADO_ELIMINADA)
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_DENIED)
        llamada = client.called('deny_order')[0]
        self.assertEqual(llamada[2], 'ITEM_ISSUE')
        self.assertEqual(llamada[3], 'Sin insumos')

    def test_rechazar_orden_cross_tenant_lanza_permission_error(self):
        client = FakeUberClient()
        with self.assertRaises(PermissionError):
            svc.rechazar_orden_uber(self.orden_b, self.tenant_a, client=client)
        self.assertEqual(client.calls, [])

    def test_marcar_lista_orden(self):
        client = FakeUberClient()
        orden = svc.marcar_lista_orden_uber(self.orden_a, self.tenant_a, client=client)

        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_READY)
        self.assertEqual(client.count('mark_order_ready'), 1)

    def test_marcar_lista_cross_tenant_lanza_permission_error(self):
        with self.assertRaises(PermissionError):
            svc.marcar_lista_orden_uber(self.orden_b, self.tenant_a, client=FakeUberClient())

    def test_cancelar_orden_deja_eliminada_y_canceled(self):
        client = FakeUberClient()
        orden = svc.cancelar_orden_uber(
            self.orden_a, self.tenant_a, reason_type='STORE_CLOSED', info='Cierre', client=client
        )

        self.assertEqual(orden.estado, Orden.ESTADO_ELIMINADA)
        self.assertEqual(orden.uber_order_state, Orden.UBER_STATE_CANCELED)
        self.assertEqual(client.count('cancel_order'), 1)

    def test_cancelar_orden_cross_tenant_lanza_permission_error(self):
        with self.assertRaises(PermissionError):
            svc.cancelar_orden_uber(self.orden_b, self.tenant_a, client=FakeUberClient())

    def test_orden_sin_id_externo_no_se_puede_operar(self):
        orden = Orden.all_objects.create(
            restaurante=self.tenant_a,
            cliente='Sin id',
            canal_venta=Orden.CANAL_UBER_EATS,
            turno=self.turno_a,
            cajero=self.cajero_a,
        )
        with self.assertRaises(PermissionError):
            svc.aceptar_orden_uber(orden, self.tenant_a, client=FakeUberClient())


# ==============================================================================
# Recuperación y estado de tienda
# ==============================================================================
@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class SincronizacionTests(UberEatsServiceTestBase):
    """Polling de recuperación de órdenes y sincronización online/offline."""

    def test_sincronizar_ordenes_ingesta_y_es_idempotente(self):
        client = FakeUberClient()
        client.orders_payload = {
            'orders': [
                payload_orden_uber()['order'],
                payload_orden_uber(uber_order_id='UBER-ORDER-000999')['order'],
            ]
        }

        resumen = svc.sincronizar_ordenes_uber(self.tenant_a, client=client)

        self.assertEqual(resumen['total'], 2)
        self.assertEqual(resumen['created'], 2)
        self.assertEqual(resumen['existing'], 0)
        self.assertEqual(Orden.all_objects.filter(canal_venta=Orden.CANAL_UBER_EATS).count(), 2)

        self.integracion_a.refresh_from_db()
        self.assertIsNotNone(self.integracion_a.ultima_sincronizacion)

        # Segunda pasada: todo es idempotente.
        resumen_2 = svc.sincronizar_ordenes_uber(self.tenant_a, client=client)
        self.assertEqual(resumen_2['created'], 0)
        self.assertEqual(resumen_2['existing'], 2)
        self.assertEqual(Orden.all_objects.filter(canal_venta=Orden.CANAL_UBER_EATS).count(), 2)

    def test_sincronizar_ordenes_sin_turno_rechaza_y_no_crea(self):
        TurnoCaja.objects.filter(
            restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
        ).update(estado=TurnoCaja.ESTADO_CERRADO)

        client = FakeUberClient()
        client.orders_payload = {'orders': [payload_orden_uber()['order']]}

        resumen = svc.sincronizar_ordenes_uber(self.tenant_a, client=client)

        self.assertEqual(resumen['denied_or_skipped'], 1)
        self.assertEqual(Orden.all_objects.count(), 0)
        self.assertEqual(client.count('deny_order'), 1)

    def test_sincronizar_ordenes_sin_store_id_no_llama_a_uber(self):
        self.integracion_a.uber_store_id = None
        self.integracion_a.save(update_fields=['uber_store_id'])

        client = FakeUberClient()
        resumen = svc.sincronizar_ordenes_uber(self.tenant_a, client=client)

        self.assertEqual(resumen['created'], 0)
        self.assertEqual(client.calls, [])

    def test_sincronizar_ordenes_error_de_listado_se_registra(self):
        client = FakeUberClient()
        client.list_error = UberEatsAPIError('rate limit', status_code=429)

        resumen = svc.sincronizar_ordenes_uber(self.tenant_a, client=client)

        self.assertEqual(resumen['errors'], 1)
        self.integracion_a.refresh_from_db()
        self.assertIn('Sincronización fallida', self.integracion_a.ultimo_error)

    # -- estado de tienda ---------------------------------------------
    def test_obtener_estado_tienda(self):
        client = FakeUberClient()
        resultado = svc.obtener_estado_tienda_uber(self.tenant_a, client=client)

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['status'], 'ONLINE')

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

    def test_actualizar_estado_tienda_envia_y_persiste(self):
        client = FakeUberClient()
        resultado = svc.actualizar_estado_tienda_uber(
            self.tenant_a, 'offline', reason='Cierre', client=client
        )

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['status'], 'OFFLINE')
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')
        llamada = client.called('set_store_status')[0]
        self.assertEqual(llamada[1], 'store-mainch-01')
        self.assertEqual(llamada[2], 'OFFLINE')

    def test_actualizar_estado_invalido_lanza_value_error(self):
        with self.assertRaises(ValueError):
            svc.actualizar_estado_tienda_uber(self.tenant_a, 'PAUSED', client=FakeUberClient())

    def test_apertura_de_turno_pone_tienda_online(self):
        self.integracion_a.estado_tienda_uber = 'OFFLINE'
        self.integracion_a.save(update_fields=['estado_tienda_uber'])

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=True, client=client
        )

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['status'], 'ONLINE')
        self.assertEqual(client.count('set_store_status'), 1)

    def test_cierre_de_turno_con_otro_abierto_no_apaga_la_tienda(self):
        self.integracion_a.estado_tienda_uber = 'ONLINE'
        self.integracion_a.save(update_fields=['estado_tienda_uber'])
        TurnoCaja.objects.create(
            restaurante=self.tenant_a,
            cajero=self.cajero_a,
            estado=TurnoCaja.ESTADO_ABIERTO,
            monto_inicial=Decimal('0.00'),
        )

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=False, client=client
        )

        self.assertFalse(resultado['ok'])
        self.assertEqual(resultado['status'], 'ONLINE')
        self.assertEqual(client.count('set_store_status'), 0)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

    def test_cierre_del_ultimo_turno_pone_tienda_offline(self):
        self.integracion_a.estado_tienda_uber = 'ONLINE'
        self.integracion_a.save(update_fields=['estado_tienda_uber'])
        TurnoCaja.objects.filter(pk=self.turno_a.pk).update(estado=TurnoCaja.ESTADO_CERRADO)

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=False, client=client
        )

        self.assertTrue(resultado['ok'])
        self.assertEqual(resultado['status'], 'OFFLINE')
        self.assertEqual(client.count('set_store_status'), 1)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')

    def test_error_de_uber_al_sincronizar_se_traga_y_persiste(self):
        self.integracion_a.estado_tienda_uber = 'OFFLINE'
        self.integracion_a.save(update_fields=['estado_tienda_uber'])

        client = FakeUberClient()
        with patch.object(
            client,
            'set_store_status',
            side_effect=UberEatsAPIError('Uber caído', status_code=503),
        ):
            resultado = svc.sincronizar_estado_tienda_por_turno(
                self.tenant_a, turno_abierto=True, client=client
            )

        self.assertFalse(resultado['ok'])
        self.integracion_a.refresh_from_db()
        self.assertIn('Uber caído', self.integracion_a.ultimo_error)

    def test_config_error_al_sincronizar_no_propaga(self):
        client = FakeUberClient()
        with patch.object(
            client, 'set_store_status', side_effect=UberEatsConfigError('sin credenciales')
        ):
            resultado = svc.sincronizar_estado_tienda_por_turno(
                self.tenant_a, turno_abierto=True, client=client
            )
        self.assertFalse(resultado['ok'])
        self.assertIn('sin credenciales', resultado['detail'])

    def test_integracion_inactiva_no_sincroniza_estado(self):
        self.integracion_a.activa = False
        self.integracion_a.save(update_fields=['activa'])

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=True, client=client
        )

        self.assertFalse(resultado['ok'])
        self.assertEqual(client.calls, [])

    def test_sincronizar_estado_con_turno_deshabilitado_no_llama(self):
        self.integracion_a.sincronizar_estado_con_turno = False
        self.integracion_a.save(update_fields=['sincronizar_estado_con_turno'])

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=True, client=client
        )

        self.assertFalse(resultado['ok'])
        self.assertEqual(client.calls, [])

    def test_restaurante_sin_delivery_no_sincroniza_estado(self):
        Restaurante.objects.filter(pk=self.tenant_a.pk).update(modulo_delivery=False)
        self.tenant_a.refresh_from_db()

        client = FakeUberClient()
        resultado = svc.sincronizar_estado_tienda_por_turno(
            self.tenant_a, turno_abierto=True, client=client
        )

        self.assertFalse(resultado['ok'])
        self.assertEqual(client.calls, [])
