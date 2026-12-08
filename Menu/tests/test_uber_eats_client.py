"""
Tests del cliente Uber Eats Marketplace (Fase 2 del MVP).

Ninguna prueba toca la red: `urllib.request.urlopen` se parchea en cada test y se
inspeccionan las peticiones capturadas (URL, método, headers, body). Cubre:

1. Helpers de seguridad y dinero (HMAC, `amount_e5`, RFC3339, anti-SSRF).
2. OAuth 2.0: obtención, caché por tenant, y refresco automático ante 401.
3. Order Suite: get/list/accept/deny/cancel/ready/update-ready-time.
4. Store Suite: lectura y cambio de estado online/offline.
5. `for_integracion`: precedencia de credenciales y cambio de entorno.
6. Clasificación de errores reintentables.
"""

import hashlib
import hmac
import io
import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone as django_timezone

from Menu.models import IntegracionUberEats, Restaurante
from Menu.services import uber_eats_client as uber
from Menu.services.uber_eats_client import (
    UberEatsAPIError,
    UberEatsClient,
    UberEatsConfigError,
    amount_e5_to_decimal,
    format_rfc3339,
    validate_uber_resource_href,
    verify_webhook_signature,
)

CLIENT_ID = 'test-client-id'
CLIENT_SECRET = 'test-client-secret'


class FakeResponse:
    """Respuesta mínima compatible con el context manager de urlopen."""

    def __init__(self, status=200, body=None):
        if body is None:
            body = b'{}'
        elif isinstance(body, str):
            body = body.encode('utf-8')
        elif not isinstance(body, bytes):
            body = json.dumps(body).encode('utf-8')
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class UberClientTestBase(TestCase):
    """Base con caché limpia y helpers para capturar peticiones salientes."""

    def setUp(self):
        cache.clear()
        self._urlopen_patch = None

    def tearDown(self):
        cache.clear()

    def make_client(self, **kwargs):
        params = {
            'client_id': CLIENT_ID,
            'client_secret': CLIENT_SECRET,
            'sandbox': True,
        }
        params.update(kwargs)
        return UberEatsClient(**params)

    @staticmethod
    def capture_request(mock_urlopen, index=-1):
        """Extrae (url, method, headers, body) de la petición número `index`."""
        args, kwargs = mock_urlopen.call_args_list[index]
        request = args[0] if args else kwargs.get('request')
        headers = {k.lower(): v for k, v in request.headers.items()}
        body = request.data
        if isinstance(body, bytes):
            body = body.decode('utf-8')
        return request.full_url, request.get_method(), headers, body

    @staticmethod
    def http_error(status, body=None, url='https://test-api.uber.com/x'):
        payload = body if body is not None else {'code': 'bad_request', 'message': 'boom'}
        if not isinstance(payload, (bytes, str)):
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        return HTTPError(url, status, 'error', {}, io.BytesIO(payload))


# ==============================================================================
# 1. Helpers
# ==============================================================================
class WebhookSignatureTests(UberClientTestBase):
    """Verificación HMAC-SHA256 del header X-Uber-Signature."""

    def _firma(self, body, secret=CLIENT_SECRET):
        return hmac.new(
            secret.encode('utf-8'), body, hashlib.sha256
        ).hexdigest()

    def test_firma_valida(self):
        body = b'{"event_type": "orders.notification"}'
        self.assertTrue(verify_webhook_signature(body, self._firma(body), CLIENT_SECRET))

    def test_firma_hex_es_case_insensitive(self):
        body = b'{"event_id": "abc"}'
        self.assertTrue(
            verify_webhook_signature(body, self._firma(body).upper(), CLIENT_SECRET)
        )

    def test_cuerpo_manipulado_falla(self):
        original = b'{"amount": 10}'
        firma = self._firma(original)
        self.assertFalse(
            verify_webhook_signature(b'{"amount": 99}', firma, CLIENT_SECRET)
        )

    def test_secreto_incorrecto_falla(self):
        body = b'{"event_id": "abc"}'
        self.assertFalse(
            verify_webhook_signature(body, self._firma(body), 'otro-secreto')
        )

    def test_entradas_vacias_devuelven_false(self):
        body = b'{"event_id": "abc"}'
        self.assertFalse(verify_webhook_signature(body, '', CLIENT_SECRET))
        self.assertFalse(verify_webhook_signature(body, self._firma(body), ''))
        self.assertFalse(verify_webhook_signature(b'', '', ''))


class AmountE5Tests(UberClientTestBase):
    """Conversión monetaria exacta de amount_e5 a Decimal."""

    def test_conversion_exacta(self):
        self.assertEqual(amount_e5_to_decimal(12345), Decimal('0.12'))
        self.assertEqual(amount_e5_to_decimal(150000), Decimal('1.50'))
        self.assertEqual(amount_e5_to_decimal('10000000'), Decimal('100.00'))

    def test_redondeo_half_up(self):
        # 0.000005 -> 0.00 ; 0.000015 -> 0.01 (half up, no banker's rounding)
        self.assertEqual(amount_e5_to_decimal(1), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal(5), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal(15), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal(150), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal(250), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal(500), Decimal('0.01'))
        self.assertEqual(amount_e5_to_decimal(1500), Decimal('0.02'))

    def test_tipo_decimal_y_no_float(self):
        resultado = amount_e5_to_decimal(199999)
        self.assertIsInstance(resultado, Decimal)
        self.assertEqual(resultado, Decimal('2.00'))

    def test_cero_negativo_y_none(self):
        self.assertEqual(amount_e5_to_decimal(0), Decimal('0.00'))
        self.assertEqual(amount_e5_to_decimal('-150000'), Decimal('-1.50'))
        self.assertEqual(amount_e5_to_decimal(None), Decimal('0.00'))

    def test_valor_invalido_lanza_value_error(self):
        with self.assertRaises(ValueError):
            amount_e5_to_decimal('no-es-numero')
        with self.assertRaises(ValueError):
            amount_e5_to_decimal(True)


class Rfc3339Tests(UberClientTestBase):
    """Normalización de timestamps."""

    def test_datetime_aware_se_normaliza_a_utc(self):
        aware = datetime(2023, 1, 4, 13, 50, 5, tzinfo=timezone.utc)
        self.assertEqual(format_rfc3339(aware), '2023-01-04T13:50:05Z')

    def test_datetime_naive_se_asume_utc(self):
        naive = datetime(2023, 1, 4, 18, 50, 5)
        self.assertEqual(format_rfc3339(naive), '2023-01-04T18:50:05Z')

    def test_datetime_django_aware(self):
        aware = django_timezone.now()
        self.assertTrue(format_rfc3339(aware).endswith('Z'))

    def test_string_valido_se_preserva(self):
        self.assertEqual(
            format_rfc3339('2023-01-04T18:50:05.000Z'), '2023-01-04T18:50:05.000Z'
        )

    def test_string_vacio_o_invalido_falla(self):
        for invalido in ('', '   ', 'ayer', '2023-01-04'):
            with self.assertRaises(ValueError):
                format_rfc3339(invalido)


class ValidateResourceHrefTests(UberClientTestBase):
    """Allowlist anti-SSRF para URLs absolutas."""

    def test_urls_validas(self):
        for url in (
            'https://api.uber.com/v1/delivery/order/abc',
            'https://test-api.uber.com/v1/delivery/store/xyz/orders',
            'https://api.uber.com/v1/eats/stores',
            'https://api.uber.com/v2/eats/stores',
        ):
            self.assertEqual(validate_uber_resource_href(url), url)

    def test_http_rechazado(self):
        with self.assertRaises(ValueError):
            validate_uber_resource_href('http://api.uber.com/v1/delivery/order/abc')

    def test_host_desconocido_rechazado(self):
        with self.assertRaises(ValueError):
            validate_uber_resource_href('https://evil.com/v1/delivery/order/abc')

    def test_ip_de_metadata_rechazada(self):
        with self.assertRaises(ValueError):
            validate_uber_resource_href('https://169.254.169.254/v1/delivery/order/abc')

    def test_ruta_inesperada_rechazada(self):
        with self.assertRaises(ValueError):
            validate_uber_resource_href('https://api.uber.com/admin/secret')

    def test_host_extra_permitido(self):
        url = 'https://api-mi-tenant.example.com/v1/delivery/order/abc'
        self.assertEqual(
            validate_uber_resource_href(
                url, extra_allowed_hosts=['https://api-mi-tenant.example.com']
            ),
            url,
        )

    def test_url_vacia_o_con_credenciales_falla(self):
        for url in ('', '   ', 'https://user:pw@api.uber.com/v1/delivery/order/abc'):
            with self.assertRaises(ValueError):
                validate_uber_resource_href(url)


# ==============================================================================
# 2. OAuth 2.0
# ==============================================================================
@patch('Menu.services.uber_eats_client.urlopen')
class OAuthTokenTests(UberClientTestBase):
    """Obtención, caché y refresco de access tokens."""

    def _token_response(self, token='token-a', expires_in=2592000):
        return FakeResponse(200, {
            'access_token': token,
            'expires_in': expires_in,
            'token_type': 'Bearer',
            'scope': 'eats.order',
        })

    def test_fetch_token_form_encoded(self, mock_urlopen):
        mock_urlopen.return_value = self._token_response()
        client = self.make_client()

        token = client.get_access_token(client.order_scope)

        self.assertEqual(token, 'token-a')
        url, method, headers, body = self.capture_request(mock_urlopen)
        self.assertEqual(url, 'https://sandbox-auth.uber.com/oauth/v2/token')
        self.assertEqual(method, 'POST')
        self.assertEqual(headers['content-type'], 'application/x-www-form-urlencoded')
        self.assertIn('grant_type=client_credentials', body)
        self.assertIn('client_id=test-client-id', body)
        self.assertIn('scope=eats.order', body)

    def test_token_en_cache_evita_segunda_llamada(self, mock_urlopen):
        mock_urlopen.return_value = self._token_response()
        client = self.make_client()

        client.get_access_token('eats.order')
        client.get_access_token('eats.order')

        self.assertEqual(mock_urlopen.call_count, 1)

    def test_cache_separada_por_tenant(self, mock_urlopen):
        mock_urlopen.return_value = self._token_response()
        cliente_a = self.make_client(client_id='tenant-a', client_secret='sa')
        cliente_b = self.make_client(client_id='tenant-b', client_secret='sb')

        cliente_a.get_access_token('eats.order')
        cliente_b.get_access_token('eats.order')

        # Un token por tenant: nunca se comparte caché entre client_id distintos.
        self.assertEqual(mock_urlopen.call_count, 2)
        urls = [
            self.capture_request(mock_urlopen, i)[0]
            for i in range(mock_urlopen.call_count)
        ]
        self.assertTrue(all(u.endswith('/oauth/v2/token') for u in urls))
        self.assertNotEqual(
            cliente_a._token_cache_key('eats.order'),
            cliente_b._token_cache_key('eats.order'),
        )

    def test_cache_separada_por_entorno(self, mock_urlopen):
        sandbox = self.make_client(sandbox=True)
        prod = self.make_client(sandbox=False)
        self.assertNotEqual(
            sandbox._token_cache_key('eats.order'),
            prod._token_cache_key('eats.order'),
        )

    def test_force_refresh_ignora_cache(self, mock_urlopen):
        mock_urlopen.side_effect = [
            self._token_response('token-viejo'),
            self._token_response('token-nuevo'),
        ]
        client = self.make_client()

        self.assertEqual(client.get_access_token('eats.order'), 'token-viejo')
        self.assertEqual(
            client.get_access_token('eats.order', force_refresh=True), 'token-nuevo'
        )
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_401_renueva_token_y_reintenta(self, mock_urlopen):
        mock_urlopen.side_effect = [
            self._token_response('token-viejo'),
            self.http_error(401, {'code': 'unauthorized', 'message': 'expired'}),
            self._token_response('token-nuevo'),
            FakeResponse(200, {'order': {'id': 'orden-1', 'state': 'OFFERED'}}),
        ]
        client = self.make_client()

        resultado = client.get_order('orden-1')

        self.assertEqual(resultado['order']['id'], 'orden-1')
        self.assertEqual(mock_urlopen.call_count, 4)
        ultima_url, metodo, headers, _ = self.capture_request(mock_urlopen)
        self.assertEqual(
            ultima_url,
            'https://test-api.uber.com/v1/delivery/order/orden-1'
            '?expand=carts%2Cpayment%2Cdeliveries',
        )
        self.assertEqual(metodo, 'GET')
        self.assertEqual(headers['authorization'], 'Bearer token-nuevo')

    def test_401_persistente_se_propaga(self, mock_urlopen):
        mock_urlopen.side_effect = [
            self._token_response('token-viejo'),
            self.http_error(401, {'code': 'unauthorized', 'message': 'nope'}),
            self._token_response('token-nuevo'),
            self.http_error(401, {'code': 'unauthorized', 'message': 'nope'}),
        ]
        client = self.make_client()

        with self.assertRaises(UberEatsAPIError) as ctx:
            client.get_order('orden-1')
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertFalse(ctx.exception.is_retryable)

    def test_error_al_pedir_token(self, mock_urlopen):
        mock_urlopen.side_effect = self.http_error(
            429, {'code': 'rate_limited', 'message': 'too many'}
        )
        client = self.make_client()

        with self.assertRaises(UberEatsAPIError) as ctx:
            client.get_access_token('eats.order')
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertTrue(ctx.exception.is_retryable)


# ==============================================================================
# 3. Order Suite
# ==============================================================================
@patch('Menu.services.uber_eats_client.urlopen')
class OrderSuiteTests(UberClientTestBase):
    """Endpoints de la Order Fulfillment API 1.0.0."""

    def _setup_token(self, mock_urlopen):
        """Deja un token válido en caché (llamada 1) y la respuesta de la operación (llamada 2).

        El token se calienta antes de encadenar la respuesta con `side_effect`, para
        que un `ValueError` de validación no consuma un ítem del side_effect y rompa
        las llamadas posteriores del mismo test.
        """
        mock_urlopen.return_value = FakeResponse(
            200, {'access_token': 'tok', 'expires_in': 3600}
        )
        client = self.make_client()
        client.get_access_token(client.order_scope)
        client.get_access_token(client.store_scope)
        self.token_calls = mock_urlopen.call_count
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = FakeResponse(200, {'ok': True})
        return client

    def expect(self, mock_urlopen, respuesta):
        """Programa la respuesta de la próxima llamada (o un error si es una excepción)."""
        if isinstance(respuesta, BaseException):
            mock_urlopen.side_effect = respuesta
        else:
            mock_urlopen.return_value = respuesta

    def ultima(self, mock_urlopen):
        return self.capture_request(mock_urlopen)

    def test_get_order_url_y_expand(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.get_order('orden-1')

        url, metodo, headers, _ = self.ultima(mock_urlopen)
        self.assertEqual(
            url,
            'https://test-api.uber.com/v1/delivery/order/orden-1'
            '?expand=carts%2Cpayment%2Cdeliveries',
        )
        self.assertEqual(metodo, 'GET')
        self.assertEqual(headers['authorization'], 'Bearer tok')

    def test_get_order_por_resource_href_valido(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        href = 'https://api.uber.com/v1/delivery/order/abc-123'

        client.get_order('abc-123', resource_href=href)

        url, _, _, _ = self.ultima(mock_urlopen)
        self.assertEqual(url, f'{href}?expand=carts%2Cpayment%2Cdeliveries')

    def test_get_order_resource_href_con_expand_existente_no_duplica(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        href = 'https://api.uber.com/v1/delivery/order/abc-123?expand=payment'

        client.get_order('abc-123', resource_href=href)

        url, _, _, _ = self.ultima(mock_urlopen)
        self.assertEqual(url, href)

    def test_get_order_rechaza_resource_href_ssrf(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        for href in (
            'http://api.uber.com/v1/delivery/order/abc',
            'https://evil.com/v1/delivery/order/abc',
            'https://169.254.169.254/v1/delivery/order/abc',
            'https://api.uber.com/admin/secrets',
        ):
            with self.assertRaises(ValueError):
                client.get_order('abc', resource_href=href)

        # La validación ocurre antes de abrir conexión: nunca se contactó la URL.
        self.assertEqual(mock_urlopen.call_count, 0)

    def test_list_orders_params(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(200, {'data': [], 'pagination_data': {}}))

        resultado = client.list_orders(
            'store-1', states=['OFFERED', 'ACCEPTED'], statuses=['ACTIVE'], page_size=20
        )

        self.assertEqual(resultado['data'], [])
        url, metodo, _, _ = self.ultima(mock_urlopen)
        self.assertTrue(url.startswith('https://test-api.uber.com/v1/delivery/store/store-1/orders?'))
        self.assertIn('state=OFFERED%2CACCEPTED', url)
        self.assertIn('status=ACTIVE', url)
        self.assertIn('page_size=20', url)
        self.assertIn('expand=carts%2Cpayment%2Cdeliveries', url)
        self.assertEqual(metodo, 'GET')

    def test_list_orders_next_page_token(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(200, {'data': []}))

        client.list_orders('store-1', next_page_token='abc123')

        url, _, _, _ = self.ultima(mock_urlopen)
        self.assertIn('next_page_token=abc123', url)

    def test_accept_order_body(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.accept_order(
            'orden-1',
            ready_for_pickup_time=datetime(2023, 1, 4, 18, 50, 5, tzinfo=timezone.utc),
            external_reference_id='POS-99',
            accepted_by='John Smith',
            order_pickup_instructions='Usa la puerta lateral',
        )

        url, metodo, headers, body = self.ultima(mock_urlopen)
        self.assertEqual(url, 'https://test-api.uber.com/v1/delivery/order/orden-1/accept')
        self.assertEqual(metodo, 'POST')
        self.assertEqual(headers['content-type'], 'application/json')
        payload = json.loads(body)
        self.assertEqual(payload['ready_for_pickup_time'], '2023-01-04T18:50:05Z')
        self.assertEqual(payload['external_reference_id'], 'POS-99')
        self.assertEqual(payload['accepted_by'], 'John Smith')
        self.assertEqual(payload['order_pickup_instructions'], 'Usa la puerta lateral')

    def test_deny_order_coerciona_client_error_code(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.deny_order(
            'orden-1', reason_type='ITEM_ISSUE', info='Sin ingredientes', client_error_code=408
        )

        url, metodo, _, body = self.ultima(mock_urlopen)
        self.assertEqual(url, 'https://test-api.uber.com/v1/delivery/order/orden-1/deny')
        self.assertEqual(metodo, 'POST')
        razon = json.loads(body)['deny_reason']
        self.assertEqual(razon['type'], 'ITEM_ISSUE')
        self.assertEqual(razon['info'], 'Sin ingredientes')
        self.assertEqual(razon['client_error_code'], '408')
        self.assertIsInstance(razon['client_error_code'], str)

    def test_deny_order_reason_invalido_lanza_value_error(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        with self.assertRaises(ValueError):
            client.deny_order('orden-1', reason_type='MOTIVO_INVENTADO')

        self.assertEqual(mock_urlopen.call_count, 0)

    def test_deny_order_con_items_invalidos(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.deny_order(
            'orden-1',
            reason_type='ITEM_ISSUE',
            info='Horno roto',
            client_error_code=408,
            invalid_items=[{
                'id': 'item-1',
                'type': 'NOT_ON_MENU',
                'client_error_code': 408,
                'info': 'Horno roto',
                'external_id': 'chz_piz_18',
            }],
        )

        _, _, _, body = self.ultima(mock_urlopen)
        razon = json.loads(body)['deny_reason']
        self.assertEqual(len(razon['item_metadata']['invalid_item']), 1)
        self.assertEqual(
            razon['item_metadata']['invalid_item'][0]['external_id'], 'chz_piz_18'
        )

    def test_cancel_order_204_no_content(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(204, b''))

        resultado = client.cancel_order('orden-1', reason_type='STORE_CLOSED', info='Cerrado')

        self.assertEqual(resultado, {})
        url, metodo, _, body = self.ultima(mock_urlopen)
        self.assertEqual(url, 'https://test-api.uber.com/v1/delivery/order/orden-1/cancel')
        self.assertEqual(metodo, 'POST')
        razon = json.loads(body)['cancellation_reason']
        self.assertEqual(razon['type'], 'STORE_CLOSED')

    def test_cancel_order_coerciona_client_error_code(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(204, b''))

        client.cancel_order('orden-1', reason_type='OTHER', client_error_code=500)

        _, _, _, body = self.ultima(mock_urlopen)
        self.assertEqual(
            json.loads(body)['cancellation_reason']['client_error_code'], '500'
        )

    def test_mark_order_ready_envia_body_vacio(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.mark_order_ready('orden-1')

        url, metodo, _, body = self.ultima(mock_urlopen)
        self.assertEqual(url, 'https://test-api.uber.com/v1/delivery/order/orden-1/ready')
        self.assertEqual(metodo, 'POST')
        self.assertEqual(json.loads(body), {})

    def test_update_ready_time(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        client.update_ready_time('orden-1', '2023-01-04T18:50:05.000Z')

        url, metodo, _, body = self.ultima(mock_urlopen)
        self.assertEqual(
            url, 'https://test-api.uber.com/v1/delivery/order/orden-1/update-ready-time'
        )
        self.assertEqual(metodo, 'POST')
        self.assertEqual(
            json.loads(body),
            {'ready_for_pickup_time': '2023-01-04T18:50:05.000Z'},
        )

    def test_respuesta_vacia_devuelve_dict(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(200, b''))

        self.assertEqual(client.mark_order_ready('orden-1'), {})

    def test_404_no_reintentable(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(
            mock_urlopen,
            self.http_error(404, {'code': 'not_found', 'message': 'Order not found'}),
        )

        with self.assertRaises(UberEatsAPIError) as ctx:
            client.get_order('inexistente')
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.error_code, 'not_found')
        self.assertIn('Order not found', ctx.exception.message)
        self.assertFalse(ctx.exception.is_retryable)


# ==============================================================================
# 4. Store Suite
# ==============================================================================
@patch('Menu.services.uber_eats_client.urlopen')
class StoreSuiteTests(UberClientTestBase):
    """Endpoints de la Store API 1.0.0."""

    def _setup_token(self, mock_urlopen):
        """Deja tokens en caché para ambos scopes y deja el mock listo para la operación."""
        mock_urlopen.return_value = FakeResponse(
            200, {'access_token': 'tok', 'expires_in': 3600}
        )
        client = self.make_client()
        client.get_access_token(client.order_scope)
        client.get_access_token(client.store_scope)
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = FakeResponse(200, {'ok': True})
        return client

    def expect(self, mock_urlopen, respuesta):
        """Programa la respuesta de la próxima llamada (o un error si es una excepción)."""
        if isinstance(respuesta, BaseException):
            mock_urlopen.side_effect = respuesta
        else:
            mock_urlopen.return_value = respuesta

    def ultima(self, mock_urlopen):
        return self.capture_request(mock_urlopen)

    def test_get_store_status(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(
            mock_urlopen,
            FakeResponse(200, {
                'status': 'ONLINE',
                'is_offline_until': '2024-01-01T02:07:14.000Z',
                'offline_reason': 'store is closed for day',
            }),
        )

        resultado = client.get_store_status('store-1')

        self.assertEqual(resultado['status'], 'ONLINE')
        url, metodo, headers, _ = self.ultima(mock_urlopen)
        self.assertEqual(
            url, 'https://test-api.uber.com/v1/delivery/store/store-1/status'
        )
        self.assertEqual(metodo, 'GET')
        self.assertEqual(headers['authorization'], 'Bearer tok')

    def test_set_store_status_online(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(
            mock_urlopen, FakeResponse(200, {'status': 'ONLINE', 'previous_status': 'OFFLINE'})
        )

        resultado = client.set_store_status('store-1', 'ONLINE')

        self.assertEqual(resultado['status'], 'ONLINE')
        url, metodo, _, body = self.ultima(mock_urlopen)
        self.assertEqual(
            url, 'https://test-api.uber.com/v1/delivery/store/store-1/update-store-status'
        )
        self.assertEqual(metodo, 'POST')
        self.assertEqual(json.loads(body), {'status': 'ONLINE'})

    def test_set_store_status_offline_con_is_offline_until(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(mock_urlopen, FakeResponse(200, {'status': 'OFFLINE'}))

        client.set_store_status(
            'store-1',
            'OFFLINE',
            reason='Mantenimiento programado',
            is_offline_until='2023-06-21T17:08:30+00:00',
        )

        _, _, _, body = self.ultima(mock_urlopen)
        payload = json.loads(body)
        self.assertEqual(payload['status'], 'OFFLINE')
        self.assertEqual(payload['reason'], 'Mantenimiento programado')
        self.assertEqual(payload['is_offline_until'], '2023-06-21T17:08:30+00:00')

    def test_set_store_status_rechaza_paused(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)

        with self.assertRaises(ValueError):
            client.set_store_status('store-1', 'PAUSED')

        # Uber sólo admite ONLINE/OFFLINE: la validación ocurre antes de la red.
        self.assertEqual(mock_urlopen.call_count, 0)

    def test_get_store_details(self, mock_urlopen):
        client = self._setup_token(mock_urlopen)
        self.expect(
            mock_urlopen, FakeResponse(200, {'id': 'store-1', 'name': 'Pizza Palace'})
        )

        resultado = client.get_store_details('store-1')

        self.assertEqual(resultado['name'], 'Pizza Palace')
        url, metodo, _, _ = self.ultima(mock_urlopen)
        self.assertEqual(url, 'https://test-api.uber.com/v1/delivery/store/store-1')
        self.assertEqual(metodo, 'GET')


# ==============================================================================
# 5. Construcción del cliente / multi-tenant
# ==============================================================================
@override_settings(
    UBER_EATS_CLIENT_ID='settings-client-id',
    UBER_EATS_CLIENT_SECRET='settings-secret',
    UBER_EATS_SANDBOX=True,
    UBER_EATS_API_BASE_URL='',
    UBER_EATS_AUTH_BASE_URL='',
    UBER_EATS_ORDER_SCOPE='eats.order',
    UBER_EATS_STORE_SCOPE='eats.store eats.store.status.write',
    UBER_EATS_TIMEOUT_SECONDS=8.0,
)
class ForIntegracionTests(UberClientTestBase):
    """Precedencia de credenciales y selección de entorno."""

    def setUp(self):
        super().setUp()
        self.restaurante = Restaurante.objects.create(
            nombre='Mainch Central', slug='mainch-central', activo=True
        )
        self.integracion = IntegracionUberEats.objects.create(
            restaurante=self.restaurante, sandbox_mode=True
        )

    def test_usa_credenciales_del_tenant_sobre_settings(self):
        self.integracion.set_credenciales({
            'client_id': 'tenant-client-id',
            'client_secret': 'tenant-secret',
        })
        self.integracion.save()

        recargada = IntegracionUberEats.all_objects.get(pk=self.integracion.pk)
        client = UberEatsClient.for_integracion(recargada)

        self.assertEqual(client.client_id, 'tenant-client-id')
        self.assertEqual(client.client_secret, 'tenant-secret')

    def test_fallback_a_settings_sin_credenciales_propias(self):
        client = UberEatsClient.for_integracion(self.integracion)

        self.assertEqual(client.client_id, 'settings-client-id')
        self.assertEqual(client.client_secret, 'settings-secret')
        self.assertTrue(client.sandbox)
        self.assertEqual(client.api_base_url, uber.SANDBOX_API_BASE_URL)
        self.assertEqual(client.auth_base_url, uber.SANDBOX_AUTH_BASE_URL)

    def test_sin_credenciales_ni_settings_lanza_config_error(self):
        with override_settings(UBER_EATS_CLIENT_ID='', UBER_EATS_CLIENT_SECRET=''):
            with self.assertRaises(UberEatsConfigError):
                UberEatsClient.for_integracion(self.integracion)

    def test_sandbox_mode_false_usa_produccion(self):
        self.integracion.sandbox_mode = False
        self.integracion.save()

        client = UberEatsClient.for_integracion(self.integracion)

        self.assertFalse(client.sandbox)
        self.assertEqual(client.api_base_url, uber.PROD_API_BASE_URL)
        self.assertEqual(client.auth_base_url, uber.PROD_AUTH_BASE_URL)

    def test_scopes_del_tenant_son_respetados(self):
        self.integracion.set_credenciales({
            'client_id': 'tenant-client-id',
            'client_secret': 'tenant-secret',
            'order_scope': 'eats.store.orders.read',
            'store_scope': 'eats.store',
        })
        self.integracion.save()

        recargada = IntegracionUberEats.all_objects.get(pk=self.integracion.pk)
        client = UberEatsClient.for_integracion(recargada)

        self.assertEqual(client.order_scope, 'eats.store.orders.read')
        self.assertEqual(client.store_scope, 'eats.store')

    def test_timeout_por_defecto_desde_settings(self):
        client = UberEatsClient.for_integracion(self.integracion)
        self.assertEqual(client.timeout, 8.0)

    def test_ignora_base_urls_legacy_del_tenant(self):
        """SSRF (P1): una fila legacy con base URLs del tenant nunca las impone."""
        self.integracion.set_credenciales({
            'client_id': 'tenant-client-id',
            'client_secret': 'tenant-secret',
            'api_base_url': 'https://169.254.169.254',
            'auth_base_url': 'https://attacker.example',
        })
        self.integracion.save()

        recargada = IntegracionUberEats.all_objects.get(pk=self.integracion.pk)
        client = UberEatsClient.for_integracion(recargada)

        self.assertEqual(client.api_base_url, uber.SANDBOX_API_BASE_URL)
        self.assertEqual(client.auth_base_url, uber.SANDBOX_AUTH_BASE_URL)

    def test_settings_pueden_definir_base_urls(self):
        """Las base URLs solo pueden venir de settings (operador de plataforma)."""
        with override_settings(
            UBER_EATS_API_BASE_URL='https://api.uber.com',
            UBER_EATS_AUTH_BASE_URL='https://auth.uber.com',
        ):
            client = UberEatsClient.for_integracion(self.integracion)

        self.assertEqual(client.api_base_url, 'https://api.uber.com')
        self.assertEqual(client.auth_base_url, 'https://auth.uber.com')

    def test_settings_con_host_no_autorizado_se_rechaza(self):
        with override_settings(UBER_EATS_API_BASE_URL='https://169.254.169.254'):
            with self.assertRaises(UberEatsConfigError):
                UberEatsClient.for_integracion(self.integracion)

    def test_init_rechaza_credenciales_vacias(self):
        with self.assertRaises(UberEatsConfigError):
            UberEatsClient(client_id='', client_secret='x')
        with self.assertRaises(UberEatsConfigError):
            UberEatsClient(client_id='x', client_secret='   ')


# ==============================================================================
# 5b. Validación anti-SSRF de base URLs
# ==============================================================================
class ValidateBaseUrlTests(UberClientTestBase):
    """`validate_uber_base_url` acepta solo https + hosts oficiales de Uber."""

    def test_acepta_hosts_oficiales_y_normaliza_la_barra_final(self):
        self.assertEqual(
            uber.validate_uber_base_url(
                'https://test-api.uber.com/', uber.ALLOWED_UBER_API_HOSTS
            ),
            'https://test-api.uber.com',
        )
        self.assertEqual(
            uber.validate_uber_base_url(
                'https://sandbox-auth.uber.com', uber.ALLOWED_UBER_AUTH_HOSTS
            ),
            'https://sandbox-auth.uber.com',
        )

    def test_allowlist_de_hosts_de_auth(self):
        self.assertIn('auth.uber.com', uber.ALLOWED_UBER_AUTH_HOSTS)
        self.assertIn('sandbox-auth.uber.com', uber.ALLOWED_UBER_AUTH_HOSTS)
        self.assertNotIn('api.uber.com', uber.ALLOWED_UBER_AUTH_HOSTS)

    def test_rechaza_http_y_hosts_desconocidos(self):
        prohibidas = (
            'http://test-api.uber.com',
            'https://attacker.example',
            'https://169.254.169.254',
            'https://api.uber.com.evil.example',
            'https://evil.example/api.uber.com',
            '',
            None,
        )
        for url in prohibidas:
            with self.assertRaises(UberEatsConfigError, msg=f'{url!r} fue aceptada'):
                uber.validate_uber_base_url(url, uber.ALLOWED_UBER_API_HOSTS)

    def test_rechaza_credenciales_embebidas(self):
        with self.assertRaises(UberEatsConfigError):
            uber.validate_uber_base_url(
                'https://user:pass@test-api.uber.com', uber.ALLOWED_UBER_API_HOSTS
            )

    def test_init_del_cliente_rechaza_base_urls_arbitrarias(self):
        """SSRF (P1): el constructor jamás acepta un host no autorizado."""
        with self.assertRaises(UberEatsConfigError):
            self.make_client(auth_base_url='https://attacker.example')
        with self.assertRaises(UberEatsConfigError):
            self.make_client(api_base_url='https://169.254.169.254')

    def test_init_acepta_base_urls_oficiales(self):
        client = self.make_client(
            api_base_url='https://test-api.uber.com',
            auth_base_url='https://sandbox-auth.uber.com',
        )
        self.assertEqual(client.api_base_url, 'https://test-api.uber.com')
        self.assertEqual(client.auth_base_url, 'https://sandbox-auth.uber.com')


# ==============================================================================
# 6. Clasificación de errores
# ==============================================================================
class UberEatsAPIErrorTests(UberClientTestBase):
    """`is_retryable` distingue fallos transitorios de definitivos."""

    def test_5xx_es_reintentable(self):
        for status in (500, 502, 503, 504):
            self.assertTrue(UberEatsAPIError('boom', status_code=status).is_retryable)

    def test_429_y_408_son_reintentables(self):
        for status in (429, 408):
            self.assertTrue(UberEatsAPIError('boom', status_code=status).is_retryable)

    def test_timeout_sin_status_es_reintentable(self):
        self.assertTrue(UberEatsAPIError('timeout').is_retryable)

    def test_4xx_definitivos_no_son_reintentables(self):
        for status in (400, 401, 403, 404):
            self.assertFalse(UberEatsAPIError('boom', status_code=status).is_retryable)

    @patch('Menu.services.uber_eats_client.urlopen')
    def test_error_de_red_se_traduce_a_api_error(self, mock_urlopen):
        mock_urlopen.side_effect = URLError('connection refused')
        client = self.make_client()

        with self.assertRaises(UberEatsAPIError) as ctx:
            client.get_access_token('eats.order')
        self.assertIsNone(ctx.exception.status_code)
        self.assertTrue(ctx.exception.is_retryable)
