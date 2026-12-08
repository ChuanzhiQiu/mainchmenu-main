"""
Tests de la Fase 4: API HTTP de Uber Eats Marketplace (webhook + endpoints POS).

Cobertura:

1. **Webhook** (`POST /api/integrations/uber-eats/webhook/`): HMAC válido -> 200 con
   cuerpo vacío (contrato de Uber), firma inválida/ausente -> 401, GET -> 405,
   error reintentable -> 503 y `@csrf_exempt` verificado con CSRF *enforced*.
2. **Auth y gate de módulo**: sin sesión de restaurante -> 401; `modulo_delivery`
   apagado -> 403.
3. **Configuración**: guarda store id + credenciales Fernet, `GET` nunca filtra
   secretos, `uber_store_id` duplicado de otro tenant -> 409 y un `restaurante_id`
   inyectado en el payload se ignora.
4. **Estado de tienda**: `GET` en vivo y `?local=1`, `POST` ONLINE/OFFLINE y rechazo
   de estados inválidos con 400.
5. **Ciclo de vida**: aceptar/rechazar/lista/cancelar/sincronizar + aislamiento
   cross-tenant (404 y CERO llamadas a Uber).
6. **Hooks de turno**: abrir -> ONLINE, cerrar -> OFFLINE, y un fallo de Uber nunca
   rompe la apertura/cierre de caja.
"""

import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings

from Menu.models import (
    Cajero,
    IntegracionUberEats,
    Orden,
    PerfilAdministrador,
    Plato,
    Restaurante,
    TurnoCaja,
)
from Menu.services import uber_eats_service as svc
from Menu.services.uber_eats_client import UberEatsAPIError

WEBHOOK_SECRET = 'webhook-global-secret-f4'

WEBHOOK_PATH = '/api/integrations/uber-eats/webhook/'


# ==============================================================================
# Dobles de prueba
# ==============================================================================
class FakeUberClient:
    """Cliente Uber Eats falso: registra cada llamada y permite inyectar errores."""

    def __init__(self):
        self.calls = []
        self.order_payload = {}
        self.orders_payload = {'orders': []}
        self.store_status = 'ONLINE'
        self.accept_error = None
        self.deny_error = None
        self.ready_error = None
        self.cancel_error = None
        self.set_status_error = None
        self.get_status_error = None
        self.list_error = None

    # -- Order Suite ---------------------------------------------------
    def get_order(self, order_id, expand='carts,payment,deliveries', resource_href=None):
        self.calls.append(('get_order', order_id))
        return self.order_payload

    def list_orders(self, store_id, states=None, expand=None, **kwargs):
        self.calls.append(('list_orders', store_id))
        if self.list_error is not None:
            raise self.list_error
        return self.orders_payload

    def accept_order(self, order_id, **kwargs):
        self.calls.append(('accept_order', order_id))
        if self.accept_error is not None:
            raise self.accept_error
        return {'order_id': order_id, 'state': 'ACCEPTED'}

    def deny_order(self, order_id, reason_type='OTHER', info='', **kwargs):
        self.calls.append(('deny_order', order_id))
        if self.deny_error is not None:
            raise self.deny_error
        return {'order_id': order_id, 'state': 'DENIED'}

    def mark_order_ready(self, order_id):
        self.calls.append(('mark_order_ready', order_id))
        if self.ready_error is not None:
            raise self.ready_error
        return {'order_id': order_id, 'state': 'READY'}

    def cancel_order(self, order_id, reason_type='OTHER', info='', **kwargs):
        self.calls.append(('cancel_order', order_id))
        if self.cancel_error is not None:
            raise self.cancel_error
        return {'order_id': order_id, 'state': 'CANCELED'}

    # -- Store Suite ---------------------------------------------------
    def get_store_status(self, store_id):
        self.calls.append(('get_store_status', store_id))
        if self.get_status_error is not None:
            raise self.get_status_error
        return {'status': self.store_status}

    def set_store_status(self, store_id, status, reason='', is_offline_until=None):
        self.calls.append(('set_store_status', store_id, status))
        if self.set_status_error is not None:
            raise self.set_status_error
        return {'status': status}

    # -- Utilidades ----------------------------------------------------
    def count(self, name):
        return len([c for c in self.calls if c[0] == name])

    def reset(self):
        self.calls = []


def firmar(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    """Header `X-Uber-Signature` (HMAC-SHA256 hex) del cuerpo crudo."""
    return hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()


# ==============================================================================
# Base
# ==============================================================================
class UberEatsApiTestBase(TestCase):
    """Dos tenants completos con sesión de restaurante A autenticada por defecto."""

    def setUp(self):
        self.client = Client()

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
            sandbox_mode=True,
            auto_aceptar_ordenes=False,
            sincronizar_estado_con_turno=True,
            estado_tienda_uber=IntegracionUberEats.ESTADO_OFFLINE,
        )
        self.integracion_b = IntegracionUberEats.all_objects.create(
            restaurante=self.tenant_b,
            uber_store_id='store-smash-02',
            activa=True,
            sincronizar_estado_con_turno=True,
            estado_tienda_uber=IntegracionUberEats.ESTADO_OFFLINE,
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

        self.plato_a = Plato.objects.create(
            restaurante=self.tenant_a, nombre='Hamburguesa Clásica', valor=Decimal('9000.00')
        )
        self.plato_b = Plato.objects.create(
            restaurante=self.tenant_b, nombre='Plato Ajeno', valor=Decimal('7000.00')
        )

        self.orden_a = self._crear_orden_uber(self.tenant_a, 'UBER-A-001')
        self.orden_b = self._crear_orden_uber(self.tenant_b, 'UBER-B-001')

        self.fake = FakeUberClient()
        self._patch_cliente()

        self.autenticar(self.tenant_a)

    def tearDown(self):
        self._patcher.stop()

    # -- helpers -------------------------------------------------------
    def _patch_cliente(self):
        """
        Sustituye el cliente de red por `self.fake` en la capa de servicio.

        `for_integracion` es el único punto donde el servicio construye un cliente
        real, así que se parchea a nivel de clase (afecta a todos los módulos).
        """
        self._patcher = patch.object(
            svc.UberEatsClient,
            'for_integracion',
            side_effect=lambda integracion: self.fake,
        )
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def _crear_orden_uber(self, restaurante, order_id_externo):
        return Orden.all_objects.create(
            restaurante=restaurante,
            canal_venta=Orden.CANAL_UBER_EATS,
            order_id_externo=order_id_externo,
            cliente='Cliente Uber',
            monto_total=Decimal('11500.00'),
            tipo_servicio='delivery',
            turno=TurnoCaja.all_objects.filter(restaurante=restaurante).first(),
            uber_order_state=Orden.UBER_STATE_OFFERED,
        )

    def autenticar(self, restaurante, cajero=None):
        session = self.client.session
        session['restaurante_id'] = restaurante.id
        session['active_tenant_slug'] = restaurante.slug
        if cajero is not None:
            session['cajero_id'] = cajero.id
            session['cajero_nombre'] = cajero.nombre
        session.save()

    def post_json(self, path, payload=None):
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type='application/json',
        )


# ==============================================================================
# 1. Webhook
# ==============================================================================
@override_settings(UBER_EATS_WEBHOOK_SECRET=WEBHOOK_SECRET, UBER_EATS_CLIENT_SECRET='')
class WebhookApiTests(UberEatsApiTestBase):
    """Contrato HTTP del webhook de Uber Eats."""

    def _body(self, event_id='evt-f4-1'):
        payload = {
            'event_id': event_id,
            'event_type': 'orders.notification',
            'resource_href': '/v1/delivery/order/UBER-A-001',
            'meta': {
                'user_id': self.integracion_a.uber_store_id,
                'resource_id': 'UBER-A-001',
            },
        }
        return json.dumps(payload).encode('utf-8')

    def test_firma_valida_devuelve_200_con_cuerpo_vacio(self):
        body = self._body()
        resp = self.client.post(
            WEBHOOK_PATH,
            data=body,
            content_type='application/json',
            HTTP_X_UBER_SIGNATURE=firmar(body),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'')

    def test_firma_invalida_devuelve_401(self):
        body = self._body()
        with self.assertLogs('Menu.services.uber_eats_service', level='WARNING'):
            resp = self.client.post(
                WEBHOOK_PATH,
                data=body,
                content_type='application/json',
                HTTP_X_UBER_SIGNATURE='firma-forjada',
            )
        self.assertEqual(resp.status_code, 401)

    def test_firma_ausente_devuelve_401(self):
        body = self._body()
        with self.assertLogs('Menu.services.uber_eats_service', level='WARNING'):
            resp = self.client.post(
                WEBHOOK_PATH, data=body, content_type='application/json'
            )
        self.assertEqual(resp.status_code, 401)

    def test_get_devuelve_405(self):
        self.assertEqual(self.client.get(WEBHOOK_PATH).status_code, 405)

    def test_error_reintentable_devuelve_503(self):
        body = self._body()
        with patch.object(
            svc,
            'procesar_webhook_uber_eats',
            side_effect=RuntimeError('fallo de base de datos'),
        ), self.assertLogs('Menu.views_uber_eats', level='ERROR'):
            resp = self.client.post(
                WEBHOOK_PATH,
                data=body,
                content_type='application/json',
                HTTP_X_UBER_SIGNATURE=firmar(body),
            )
        self.assertEqual(resp.status_code, 503)

    def test_csrf_exempt_permite_post_sin_token(self):
        """Con CSRF *enforced* el webhook sigue funcionando (Uber no envía token)."""
        cliente_estricto = Client(enforce_csrf_checks=True)
        body = self._body(event_id='evt-f4-csrf')
        resp = cliente_estricto.post(
            WEBHOOK_PATH,
            data=body,
            content_type='application/json',
            HTTP_X_UBER_SIGNATURE=firmar(body),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b'')


# ==============================================================================
# 2. Auth y gate de módulo
# ==============================================================================
class AuthYModuloTests(UberEatsApiTestBase):
    """Los endpoints de POS exigen sesión de restaurante y el módulo delivery."""

    RUTAS_POST = (
        '/api/uber-eats/config/',
        '/api/uber-eats/store/status/',
        '/api/uber-eats/orders/sync/',
        '/api/uber-eats/orders/1/accept/',
        '/api/uber-eats/orders/1/deny/',
        '/api/uber-eats/orders/1/ready/',
        '/api/uber-eats/orders/1/cancel/',
    )

    def test_sin_sesion_devuelve_401(self):
        cliente = Client()
        for ruta in self.RUTAS_POST:
            resp = cliente.post(
                ruta, data=json.dumps({}), content_type='application/json'
            )
            self.assertEqual(resp.status_code, 401, f'{ruta} -> {resp.status_code}')

    def test_sin_sesion_get_config_no_devuelve_200(self):
        cliente = Client()
        resp = cliente.get('/api/uber-eats/config/')
        self.assertEqual(resp.status_code, 401)

    def test_modulo_delivery_apagado_devuelve_403(self):
        self.tenant_a.modulo_delivery = False
        self.tenant_a.save(update_fields=['modulo_delivery'])

        resp = self.client.get('/api/uber-eats/config/')
        self.assertEqual(resp.status_code, 403)

        resp = self.post_json('/api/uber-eats/orders/sync/')
        self.assertEqual(resp.status_code, 403)


# ==============================================================================
# 3. Configuración
# ==============================================================================
class ConfigApiTests(UberEatsApiTestBase):
    """`GET`/`POST /api/uber-eats/config/` con secretos siempre enmascarados."""

    def test_get_devuelve_config_sin_secretos(self):
        self.integracion_a.set_credenciales(
            {'client_id': 'cid-a', 'client_secret': 'SUPER-SECRETO', 'webhook_secret': 'WH-SECRETO'}
        )
        self.integracion_a.save()

        resp = self.client.get('/api/uber-eats/config/')
        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.content.decode('utf-8')

        self.assertNotIn('SUPER-SECRETO', cuerpo)
        self.assertNotIn('WH-SECRETO', cuerpo)
        self.assertNotIn('"client_secret"', cuerpo)
        self.assertNotIn('"webhook_secret"', cuerpo)
        self.assertNotIn('credenciales_cifradas', cuerpo)

        data = resp.json()
        self.assertTrue(data['has_client_id'])
        self.assertTrue(data['has_client_secret'])
        self.assertTrue(data['tiene_credenciales_propias'])
        self.assertEqual(data['uber_store_id'], 'store-mainch-01')
        self.assertEqual(data['webhook_path'], '/api/integrations/uber-eats/webhook/')

    def test_post_guarda_store_id_y_credenciales_fernet(self):
        resp = self.post_json('/api/uber-eats/config/', {
            'uber_store_id': 'store-nuevo-99',
            'activa': True,
            'sandbox_mode': False,
            'auto_aceptar_ordenes': True,
            'tiempo_preparacion_minutos': 25,
            'client_id': 'cid-nuevo',
            'client_secret': 'secret-nuevo',
            'webhook_secret': 'wh-nuevo',
        })
        self.assertEqual(resp.status_code, 200, resp.content)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.uber_store_id, 'store-nuevo-99')
        self.assertTrue(self.integracion_a.activa)
        self.assertFalse(self.integracion_a.sandbox_mode)
        self.assertTrue(self.integracion_a.auto_aceptar_ordenes)
        self.assertEqual(self.integracion_a.tiempo_preparacion_minutos, 25)

        creds = self.integracion_a.get_credenciales()
        self.assertEqual(creds['client_id'], 'cid-nuevo')
        self.assertEqual(creds['client_secret'], 'secret-nuevo')
        self.assertEqual(creds['webhook_secret'], 'wh-nuevo')

        # El secreto nunca vuelve en la respuesta.
        self.assertNotIn('secret-nuevo', resp.content.decode('utf-8'))

    def test_post_parcial_no_borra_el_secreto_existente(self):
        self.integracion_a.set_credenciales({'client_id': 'cid-viejo', 'client_secret': 'KEEP-ME'})
        self.integracion_a.save()

        resp = self.post_json('/api/uber-eats/config/', {'client_id': 'cid-actualizado'})
        self.assertEqual(resp.status_code, 200, resp.content)

        self.integracion_a.refresh_from_db()
        creds = self.integracion_a.get_credenciales()
        self.assertEqual(creds['client_id'], 'cid-actualizado')
        self.assertEqual(creds['client_secret'], 'KEEP-ME')

    def test_store_id_duplicado_de_otro_tenant_devuelve_409(self):
        resp = self.post_json('/api/uber-eats/config/', {
            'uber_store_id': self.integracion_b.uber_store_id,
        })
        self.assertEqual(resp.status_code, 409)
        cuerpo = resp.content.decode('utf-8')
        self.assertNotIn(self.tenant_b.nombre, cuerpo)
        self.assertNotIn(self.integracion_b.uber_store_id, cuerpo)

        self.integracion_a.refresh_from_db()
        self.assertNotEqual(self.integracion_a.uber_store_id, self.integracion_b.uber_store_id)

    def test_restaurante_id_del_payload_se_ignora(self):
        resp = self.post_json('/api/uber-eats/config/', {
            'restaurante_id': self.tenant_b.id,
            'restaurante': self.tenant_b.id,
            'tiempo_preparacion_minutos': 30,
        })
        self.assertEqual(resp.status_code, 200, resp.content)

        self.integracion_a.refresh_from_db()
        self.integracion_b.refresh_from_db()
        self.assertEqual(self.integracion_a.tiempo_preparacion_minutos, 30)
        self.assertEqual(self.integracion_b.tiempo_preparacion_minutos, 20)
        self.assertEqual(self.integracion_a.restaurante_id, self.tenant_a.id)

    def test_tiempo_preparacion_invalido_devuelve_400(self):
        for valor in (0, -5, 181, 'abc', None):
            resp = self.post_json('/api/uber-eats/config/', {'tiempo_preparacion_minutos': valor})
            self.assertEqual(resp.status_code, 400, f'{valor!r} -> {resp.status_code}')

    def test_post_rechaza_base_urls_controladas_por_el_tenant(self):
        """SSRF (P1): `api_base_url`/`auth_base_url` nunca se aceptan ni se persisten."""
        self.integracion_a.set_credenciales({'client_id': 'cid-a', 'client_secret': 'sec-a'})
        self.integracion_a.save()

        payloads = (
            {'auth_base_url': 'https://attacker.example'},
            {'api_base_url': 'https://169.254.169.254'},
            {
                'api_base_url': 'https://169.254.169.254',
                'auth_base_url': 'https://attacker.example',
            },
            # Incluso un host legítimo se rechaza: la base URL no es configurable.
            {'api_base_url': 'https://api.uber.com'},
        )
        for payload in payloads:
            resp = self.post_json('/api/uber-eats/config/', payload)
            self.assertEqual(resp.status_code, 400, f'{payload!r} -> {resp.content!r}')

            self.integracion_a.refresh_from_db()
            creds = self.integracion_a.get_credenciales()
            self.assertNotIn('api_base_url', creds)
            self.assertNotIn('auth_base_url', creds)
            # Las credenciales legítimas previas siguen intactas.
            self.assertEqual(creds['client_id'], 'cid-a')
            self.assertEqual(creds['client_secret'], 'sec-a')

    def test_get_banderas_reflejan_credenciales_reales_no_la_existencia(self):
        """P2: `has_client_id`/`has_client_secret` miran las credenciales, no el PK."""
        resp = self.client.get('/api/uber-eats/config/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertEqual(data['has_client_id'], False)
        self.assertEqual(data['has_client_secret'], False)
        self.assertEqual(data['tiene_credenciales_propias'], False)
        self.assertTrue(data['existe'])

        self.integracion_a.set_credenciales(
            {'client_id': 'cid-a', 'client_secret': 'SUPER-SECRETO'}
        )
        self.integracion_a.save()

        resp = self.client.get('/api/uber-eats/config/')
        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.content.decode('utf-8')
        self.assertNotIn('SUPER-SECRETO', cuerpo)
        self.assertNotIn('cid-a', cuerpo)

        data = resp.json()
        self.assertEqual(data['has_client_id'], True)
        self.assertEqual(data['has_client_secret'], True)
        self.assertEqual(data['tiene_credenciales_propias'], True)

    def test_get_un_solo_secreto_no_marca_ambas_banderas(self):
        """P2: cada bandera se deriva de su propio secreto, no del blob Fernet."""
        self.integracion_a.set_credenciales({'client_id': 'solo-id'})
        self.integracion_a.save()

        data = self.client.get('/api/uber-eats/config/').json()
        self.assertEqual(data['has_client_id'], True)
        self.assertEqual(data['has_client_secret'], False)

    def test_get_credencial_blanco_no_marca_presencia(self):
        """P2: valores en blanco no cuentan como credencial configurada."""
        self.integracion_a.set_credenciales({'client_id': '   ', 'client_secret': ''})
        self.integracion_a.save()

        data = self.client.get('/api/uber-eats/config/').json()
        self.assertEqual(data['has_client_id'], False)
        self.assertEqual(data['has_client_secret'], False)


# ==============================================================================
# 4. Estado de tienda
# ==============================================================================
class StoreStatusApiTests(UberEatsApiTestBase):
    """`GET`/`POST /api/uber-eats/store/status/`."""

    def test_get_en_vivo_consulta_uber(self):
        resp = self.client.get('/api/uber-eats/store/status/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['status'], 'ONLINE')
        self.assertEqual(self.fake.count('get_store_status'), 1)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

    def test_get_local_usa_cache_sin_llamar_a_uber(self):
        self.integracion_a.estado_tienda_uber = IntegracionUberEats.ESTADO_ONLINE
        self.integracion_a.ultimo_error = 'error previo'
        self.integracion_a.save()

        resp = self.client.get('/api/uber-eats/store/status/?local=1')
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data['estado_tienda_uber'], 'ONLINE')
        self.assertEqual(data['ultimo_error'], 'error previo')
        self.assertIn('pausada_hasta', data)
        self.assertIn('ultima_sincronizacion', data)
        self.assertEqual(self.fake.count('get_store_status'), 0)

    def test_post_online_y_offline(self):
        resp = self.post_json('/api/uber-eats/store/status/', {'status': 'ONLINE'})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

        resp = self.post_json(
            '/api/uber-eats/store/status/',
            {'status': 'OFFLINE', 'reason': 'Sin personal'},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')
        self.assertEqual(self.fake.count('set_store_status'), 2)

    def test_post_estado_invalido_devuelve_400(self):
        resp = self.post_json('/api/uber-eats/store/status/', {'status': 'PAUSED'})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.fake.count('set_store_status'), 0)

    def test_post_error_de_uber_devuelve_502(self):
        self.fake.set_status_error = UberEatsAPIError('boom', status_code=500)
        with patch.object(
            svc, 'actualizar_estado_tienda_uber', side_effect=UberEatsAPIError('boom', status_code=500)
        ), self.assertLogs('Menu.views_uber_eats', level='WARNING'):
            resp = self.post_json('/api/uber-eats/store/status/', {'status': 'ONLINE'})
        self.assertEqual(resp.status_code, 502)


# ==============================================================================
# 5. Ciclo de vida de órdenes
# ==============================================================================
class OrderLifecycleApiTests(UberEatsApiTestBase):
    """Acciones del ciclo de vida con tenancy estricta."""

    def test_accept_happy_path(self):
        resp = self.post_json(
            f'/api/uber-eats/orders/{self.orden_a.id}/accept/',
            {'prep_minutes': 15, 'accepted_by': 'Ana', 'pickup_instructions': 'Dejar en recepción'},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data['orden_id'], self.orden_a.id)
        self.assertEqual(data['uber_order_state'], Orden.UBER_STATE_ACCEPTED)
        self.assertIn('stock_descontado', data)
        self.assertEqual(self.fake.count('accept_order'), 1)

    def test_deny_happy_path(self):
        resp = self.post_json(
            f'/api/uber-eats/orders/{self.orden_a.id}/deny/',
            {'reason_type': 'STORE_CLOSED', 'info': 'Sin stock'},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data['uber_order_state'], Orden.UBER_STATE_DENIED)
        self.assertEqual(data['estado'], Orden.ESTADO_ELIMINADA)
        self.assertEqual(self.fake.count('deny_order'), 1)

    def test_ready_happy_path(self):
        resp = self.post_json(f'/api/uber-eats/orders/{self.orden_a.id}/ready/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['uber_order_state'], Orden.UBER_STATE_READY)
        self.assertEqual(self.fake.count('mark_order_ready'), 1)

    def test_cancel_happy_path(self):
        resp = self.post_json(
            f'/api/uber-eats/orders/{self.orden_a.id}/cancel/',
            {'reason_type': 'OUT_OF_ITEMS', 'info': 'Sin insumos'},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['uber_order_state'], Orden.UBER_STATE_CANCELED)
        self.assertEqual(self.fake.count('cancel_order'), 1)

    def test_sync_devuelve_resumen(self):
        resp = self.post_json('/api/uber-eats/orders/sync/')
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertIn('total', data)
        self.assertEqual(self.fake.count('list_orders'), 1)

    def test_accept_error_de_uber_devuelve_502(self):
        with patch.object(
            svc, 'aceptar_orden_uber', side_effect=UberEatsAPIError('boom', status_code=500)
        ), self.assertLogs('Menu.views_uber_eats', level='WARNING'):
            resp = self.post_json(f'/api/uber-eats/orders/{self.orden_a.id}/accept/')
        self.assertEqual(resp.status_code, 502)
        self.assertNotIn('boom', resp.content.decode('utf-8'))


class CrossTenantIsolationApiTests(UberEatsApiTestBase):
    """Un id de otro tenant devuelve 404 y NUNCA dispara una llamada a Uber."""

    ACCIONES = ('accept', 'deny', 'ready', 'cancel')

    def test_acciones_sobre_orden_de_otro_tenant_devuelven_404(self):
        for accion in self.ACCIONES:
            self.fake.reset()
            resp = self.post_json(
                f'/api/uber-eats/orders/{self.orden_b.id}/{accion}/',
                {'reason_type': 'OTHER', 'info': 'x'},
            )
            self.assertEqual(resp.status_code, 404, f'{accion} -> {resp.status_code}')
            self.assertEqual(
                len(self.fake.calls), 0, f'{accion} disparó llamadas a Uber: {self.fake.calls}'
            )

        self.orden_b.refresh_from_db()
        self.assertEqual(self.orden_b.uber_order_state, Orden.UBER_STATE_OFFERED)
        self.assertEqual(self.orden_b.estado, Orden.ESTADO_EN_CURSO)

    def test_orden_inexistente_devuelve_404(self):
        for accion in self.ACCIONES:
            resp = self.post_json(f'/api/uber-eats/orders/999999/{accion}/')
            self.assertEqual(resp.status_code, 404)
        self.assertEqual(len(self.fake.calls), 0)

    def test_orden_de_otro_canal_devuelve_404(self):
        orden_pos = Orden.all_objects.create(
            restaurante=self.tenant_a,
            canal_venta=Orden.CANAL_LOCAL,
            cliente='Cliente POS',
            monto_total=Decimal('1000.00'),
            turno=self.turno_a,
        )
        resp = self.post_json(f'/api/uber-eats/orders/{orden_pos.id}/accept/')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.fake.count('accept_order'), 0)


# ==============================================================================
# 6. Hooks de turno
# ==============================================================================
class TurnoHooksTests(UberEatsApiTestBase):
    """Abrir/cerrar caja sincroniza la tienda sin poder romper el turno."""

    def setUp(self):
        super().setUp()
        # Sin turnos abiertos: cada prueba abre/cierra el suyo.
        TurnoCaja.all_objects.filter(restaurante=self.tenant_a).update(
            estado=TurnoCaja.ESTADO_CERRADO
        )
        self.integracion_a.sincronizar_estado_con_turno = True
        self.integracion_a.activa = True
        # La tienda arranca OFFLINE: abrir turno debe empujarla a ONLINE.
        self.integracion_a.estado_tienda_uber = IntegracionUberEats.ESTADO_OFFLINE
        self.integracion_a.save()
        self.fake.reset()

    def _abrir_turno(self):
        return self.post_json('/api/turno/abrir/', {'monto_inicial': '5000.00'})

    def test_abrir_turno_sincroniza_tienda_online(self):
        self.autenticar(self.tenant_a, cajero=self.cajero_a)

        resp = self._abrir_turno()
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()['success'])

        self.assertGreaterEqual(self.fake.count('set_store_status'), 1)
        llamadas_online = [
            c for c in self.fake.calls if c[0] == 'set_store_status' and c[2] == 'ONLINE'
        ]
        self.assertTrue(llamadas_online, self.fake.calls)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')

    def test_cerrar_turno_sincroniza_tienda_offline(self):
        self.autenticar(self.tenant_a, cajero=self.cajero_a)
        self.assertEqual(self._abrir_turno().status_code, 200)
        # La apertura dejó la tienda ONLINE: el cierre debe empujarla a OFFLINE.
        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'ONLINE')
        self.fake.reset()

        resp = self.post_json('/api/turno/cerrar/', {'monto_final_declarado': '5000.00'})
        self.assertEqual(resp.status_code, 200, resp.content)

        llamadas_offline = [
            c for c in self.fake.calls if c[0] == 'set_store_status' and c[2] == 'OFFLINE'
        ]
        self.assertTrue(llamadas_offline, self.fake.calls)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')

    def test_fallo_de_uber_no_rompe_la_apertura_de_turno(self):
        self.fake.set_status_error = UberEatsAPIError('proveedor caído', status_code=503)
        self.autenticar(self.tenant_a, cajero=self.cajero_a)

        with self.assertLogs('Menu.services.uber_eats_service', level='WARNING'):
            resp = self._abrir_turno()
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()['success'])
        self.assertTrue(
            TurnoCaja.all_objects.filter(
                restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
            ).exists()
        )

    def test_excepcion_inesperada_no_rompe_el_cierre_de_turno(self):
        self.autenticar(self.tenant_a, cajero=self.cajero_a)
        self.assertEqual(self._abrir_turno().status_code, 200)

        with patch(
            'Menu.views.sincronizar_estado_tienda_por_turno',
            side_effect=RuntimeError('inesperado'),
        ), self.assertLogs('Menu.views', level='ERROR'):
            resp = self.post_json('/api/turno/cerrar/', {'monto_final_declarado': '5000.00'})

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()['success'])
        self.assertFalse(
            TurnoCaja.all_objects.filter(
                restaurante=self.tenant_a, estado=TurnoCaja.ESTADO_ABIERTO
            ).exists()
        )

    def test_forzar_cierre_sincroniza_tienda_offline(self):
        admin = User.objects.create_superuser(
            username='admin_uber', password='password123', email='admin@test.cl'
        )
        PerfilAdministrador.objects.create(user=admin, restaurante=self.tenant_a)
        turno = TurnoCaja.all_objects.create(
            restaurante=self.tenant_a,
            cajero=self.cajero_a,
            estado=TurnoCaja.ESTADO_ABIERTO,
            monto_inicial=Decimal('1000.00'),
        )

        # Cierre forzado con la tienda ONLINE: el hook debe empujarla a OFFLINE.
        self.integracion_a.estado_tienda_uber = IntegracionUberEats.ESTADO_ONLINE
        self.integracion_a.save()
        self.fake.reset()

        self.client.login(username='admin_uber', password='password123')
        session = self.client.session
        session['restaurante_id'] = self.tenant_a.id
        session['active_tenant_slug'] = self.tenant_a.slug
        session.save()

        resp = self.post_json(
            f'/r/{self.tenant_a.slug}/api/turno/forzar-cierre/',
            {'turno_id': turno.id, 'motivo': 'Turno zombie'},
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        llamadas_offline = [
            c for c in self.fake.calls if c[0] == 'set_store_status' and c[2] == 'OFFLINE'
        ]
        self.assertTrue(llamadas_offline, self.fake.calls)

        self.integracion_a.refresh_from_db()
        self.assertEqual(self.integracion_a.estado_tienda_uber, 'OFFLINE')
