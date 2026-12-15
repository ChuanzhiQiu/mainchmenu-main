"""
Tests de Nivel 1 (Caja) para la operación diaria de la carta.

Cubre:
a) Aislamiento de UI y rol: la sesión Nivel 1 (restaurante) sólo ve el modo
   caja (``data-modo-caja``), nunca pestañas, modales ni inputs de precio de
   administrador; la navbar muestra "Edición" apuntando a ``?tab=carta_publica``
   y oculta Inventario / Cajeros / Data Análisis.
b) Operaciones diarias permitidas para caja: agotado, visible_en_carta,
   descripción, nombre_publico, fotos y archivar/reactivar platos y combos.
   Los montos (``valor`` / ``precio_menus``) quedan estrictamente intactos.
c) Operaciones bloqueadas para caja (defensa en profundidad): cualquier intento
   de tocar precios o acceder a endpoints estructurales de admin responde 403.
d) Aislamiento multi-tenant estricto: un ítem de otro restaurante jamás se
   modifica (404 / 403) y la BD ajena permanece intacta.
e) Peticiones anónimas o sin sesión de restaurante: GET redirige al login de
   restaurante; POST/AJAX responde 403 JSON.
f) Compatibilidad Opera: el admin conserva acceso completo y los <script>
   inline de las plantillas no usan optional chaining (`?.`) ni nullish
   coalescing (`??`).
"""

import io
import json
import re
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import Categoria, Menu, Plato, Restaurante

WEBP_1PX = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
PNG_1PX = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _imagen(nombre="foto.webp", contenido=WEBP_1PX, content_type="image/webp"):
    """Adjunto multipart válido para los endpoints de subida de imagen."""
    archivo = io.BytesIO(contenido)
    archivo.name = nombre
    from django.core.files.uploadedfile import SimpleUploadedFile

    return SimpleUploadedFile(nombre, archivo.read(), content_type=content_type)


class CartaCajaBaseTestCase(TestCase):
    """Dos tenants con catálogo propio + usuarios admin y caja."""

    def setUp(self):
        self.tenant = Restaurante.objects.create(
            nombre="Caja Tenant A", slug="caja-tenant-a"
        )
        self.otro = Restaurante.objects.create(
            nombre="Caja Tenant B", slug="caja-tenant-b"
        )

        # --- Catálogo Tenant A ---
        self.categoria = Categoria.objects.create(
            restaurante=self.tenant, nombre="Fondos", orden=0
        )
        self.categoria_otro = Categoria.objects.create(
            restaurante=self.otro, nombre="Fondos B", orden=0
        )
        self.plato = Plato.objects.create(
            restaurante=self.tenant,
            nombre="Lomo de cerdo",
            nombre_publico="Lomo público",
            valor=Decimal("8900.00"),
            descripcion="Con papas fritas",
            categoria=self.categoria,
            visible_en_carta=True,
            agotado=False,
            activo=True,
            imagen_url="https://cdn.example.com/lomo.webp",
        )
        self.plato_oculto = Plato.objects.create(
            restaurante=self.tenant,
            nombre="Plato oculto",
            valor=Decimal("4000.00"),
            visible_en_carta=False,
            activo=True,
        )
        self.plato_archivado = Plato.objects.create(
            restaurante=self.tenant,
            nombre="Plato archivado",
            valor=Decimal("3000.00"),
            activo=False,
        )
        self.menu = Menu.objects.create(
            restaurante=self.tenant,
            nombre="Combo Almuerzo",
            precio_menus=Decimal("6500.00"),
            descripcion="Combo diario",
            activo=True,
            visible_en_carta=True,
            agotado=False,
            imagen_url="https://cdn.example.com/combo.webp",
        )
        self.menu.platos.add(self.plato)
        self.menu_archivado = Menu.objects.create(
            restaurante=self.tenant,
            nombre="Combo archivado",
            precio_menus=Decimal("5000.00"),
            activo=False,
        )
        self.menu_archivado.platos.add(self.plato)

        # --- Catálogo Tenant B (aislamiento) ---
        self.plato_otro = Plato.objects.create(
            restaurante=self.otro,
            nombre="Plato Ajeno",
            nombre_publico="Ajeno público",
            valor=Decimal("7700.00"),
            descripcion="Ajeno desc",
            categoria=self.categoria_otro,
            visible_en_carta=True,
            agotado=False,
            activo=True,
            imagen_url="https://cdn.example.com/ajeno.webp",
        )
        self.menu_otro = Menu.objects.create(
            restaurante=self.otro,
            nombre="Combo Ajeno",
            precio_menus=Decimal("9900.00"),
            descripcion="Ajeno combo",
            activo=True,
        )
        self.menu_otro.platos.add(self.plato_otro)

        # --- Usuarios ---
        self.admin = User.objects.create_superuser(
            username="admin_caja", password="password123", email="admin@caja.cl"
        )
        self.staff = User.objects.create_user(
            username="staff_caja", password="password123", is_staff=True
        )
        self.non_staff = User.objects.create_user(
            username="cajero_caja", password="password123", is_staff=False
        )

    # ------------------------------------------------------------------ helpers
    def activar_sesion(self, tenant=None):
        """Sesión Nivel 1: restaurante_id + active_tenant_slug (usuario anónimo)."""
        tenant = tenant or self.tenant
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        for key in ("cajero_id", "cajero_nombre", "turno_id", "cajero_bloqueado"):
            session.pop(key, None)
        session.save()

    def activar_sesion_con_cajero(self, tenant=None):
        """Sesión Nivel 1 + cajero desbloqueado por PIN (session['cajero_id'])."""
        self.activar_sesion(tenant)
        session = self.client.session
        session["cajero_id"] = 1
        session["cajero_nombre"] = "Cajero PIN"
        session.save()

    def login_admin(self):
        self.client.logout()
        self.client.login(username="admin_caja", password="password123")

    def login_non_staff(self):
        self.client.logout()
        self.client.login(username="cajero_caja", password="password123")

    def post_json(self, url, payload, **extra):
        return self.client.post(
            url, data=json.dumps(payload), content_type="application/json", **extra
        )

    # URLs canónicas del tenant A (query builder helper)
    def url(self, path, tenant=None):
        return f"/r/{(tenant or self.tenant).slug}/{path.lstrip('/')}"

    def url_crud(self, tenant=None, query=""):
        return f"{self.url('crud/', tenant)}{query}"

    def url_carta_rapida_plato(self, tenant=None):
        return self.url("plato/carta-rapida/", tenant)

    def url_carta_rapida_menu(self, tenant=None):
        return self.url("menu/carta-rapida/", tenant)

    def url_toggle_plato_visible(self, tenant=None):
        return self.url("plato/toggle-carta/", tenant)

    def url_toggle_plato_activo(self, tenant=None):
        return self.url("plato/toggle-activo/", tenant)

    def url_toggle_menu_activo(self, tenant=None):
        return self.url("menu/toggle-activo/", tenant)

    def url_subir_imagen_plato(self, tenant=None):
        return self.url("plato/subir-imagen/", tenant)

    def url_subir_imagen_menu(self, tenant=None):
        return self.url("menu/subir-imagen/", tenant)


# ==============================================================================
# a) UI y aislamiento de rol (Modo Caja)
# ==============================================================================
class CajaModoUIYRoleIsolationTests(CartaCajaBaseTestCase):
    def _assert_modo_caja_ok(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["es_admin"])
        self.assertEqual(resp.context["tab"], "carta_publica")

        # Sólo activos en la carta pública
        ids_platos = {p.id for p in resp.context["platos_carta_publica"]}
        self.assertIn(self.plato.id, ids_platos)
        self.assertNotIn(self.plato_archivado.id, ids_platos)
        self.assertTrue(all(p.activo for p in resp.context["platos_carta_publica"]))
        self.assertNotIn(
            self.plato_otro.id, ids_platos, "No debe filtrar platos de otro tenant"
        )

        ids_menus = {m.id for m in resp.context["menus_carta_publica"]}
        self.assertIn(self.menu.id, ids_menus)
        self.assertNotIn(self.menu_archivado.id, ids_menus)
        self.assertTrue(all(m.activo for m in resp.context["menus_carta_publica"]))

        ids_archivados = {p.id for p in resp.context["platos_archivados_carta"]}
        self.assertIn(self.plato_archivado.id, ids_archivados)
        self.assertTrue(
            all(p.activo is False for p in resp.context["platos_archivados_carta"])
        )
        self.assertNotIn(self.plato.id, ids_archivados)

        ids_menus_arch = {m.id for m in resp.context["menus_archivados_carta"]}
        self.assertIn(self.menu_archivado.id, ids_menus_arch)
        self.assertTrue(
            all(m.activo is False for m in resp.context["menus_archivados_carta"])
        )

        html = resp.content.decode("utf-8")
        # Marcadores del modo caja presentes
        for marcador in (
            'data-modo-caja="true"',
            'data-es-admin="false"',
            "Solo Admin",
            "carta-toggle-agotado",
            "carta-toggle-activo",
            'data-filtro="archivados"',
            "carta-archivados-section",
            "carta-btn-reactivar",
        ):
            self.assertIn(marcador, html, f"Falta el marcador de modo caja: {marcador}")

        # Sin input de precio editable (la única mención permitida de la clase
        # `carta-input-precio` es el selector JS, nunca un <input>).
        self.assertNotIn('class="carta-input-precio"', html)

        # Estructura de administrador ausente
        for prohibido in (
            "Carta y Cocina",
            "Salones y Mesas",
            "modal-plato",
            "modal-menu",
            "modal-eliminar",
            "modal-receta",
            "modal-price-tiers",
            "modal-salon",
            "modal-mesa",
        ):
            self.assertNotIn(
                prohibido,
                html,
                f"La vista de caja no debe exponer estructura admin: {prohibido}",
            )

    def test_caja_anonima_get_crud_canonico(self):
        self.activar_sesion()
        resp = self.client.get(self.url_crud())
        self._assert_modo_caja_ok(resp)

    def test_caja_anonima_tab_carta(self):
        self.activar_sesion()
        resp = self.client.get(self.url_crud(query="?tab=carta"))
        self._assert_modo_caja_ok(resp)

    def test_caja_anonima_tab_mesas(self):
        self.activar_sesion()
        resp = self.client.get(self.url_crud(query="?tab=mesas"))
        self._assert_modo_caja_ok(resp)

    def test_caja_anonima_legacy_crud(self):
        self.activar_sesion()
        resp = self.client.get("/crud/")
        self._assert_modo_caja_ok(resp)

    def test_caja_con_cajero_id_pin(self):
        self.activar_sesion_con_cajero()
        for target in (self.url_crud(), "/crud/", self.url_crud(query="?tab=carta")):
            with self.subTest(target=target):
                self._assert_modo_caja_ok(self.client.get(target))

    def test_navbar_caja_en_crud(self):
        self.activar_sesion()
        resp = self.client.get(self.url_crud())
        html = resp.content.decode("utf-8")
        # Enlace "Edición" apunta a ?tab=carta_publica y marca la página activa
        self.assertIn(f'/r/{self.tenant.slug}/crud/?tab=carta_publica', html)
        self.assertIn('aria-current="page"', html)
        self.assertIn("Edición", html)
        # Módulos de administrador ocultos en la navbar
        self.assertNotIn("Data Análisis", html)
        self.assertNotIn(">Cajeros<", html)
        self.assertNotIn(f'/r/{self.tenant.slug}/inventario/', html)

    def test_navbar_caja_en_legacy_crud(self):
        self.activar_sesion()
        resp = self.client.get("/crud/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Edición", html)
        self.assertNotIn("Data Análisis", html)
        # La navbar en /crud/ conserva la URL canónica del tenant en sesión
        self.assertIn(
            f'/r/{self.tenant.slug}/crud/?tab=carta_publica',
            html.replace("\n", "").replace(" ", ""),
        )

    def test_navbar_admin_edicion_sin_tab_carta_publica(self):
        self.login_admin()
        # Con sesión de restaurante para que la navbar resuelva URLs canónicas
        self.activar_sesion()
        resp = self.client.get(self.url_crud())
        html = resp.content.decode("utf-8")

        def _enlaces_navbar(html_texto):
            """Devuelve los <a> del bloque de navegación de base.html."""
            inicio = html_texto.find("<nav")
            self.assertGreater(inicio, 0, "No se encontró la barra de navegación")
            fin = html_texto.find("</nav>", inicio)
            bloque = html_texto[inicio:fin if fin > 0 else inicio + 40000]
            return re.findall(r"<a\b[^>]*>", bloque, flags=re.DOTALL)

        hrefs = _enlaces_navbar(html)
        edicion = [h for h in hrefs if f'/r/{self.tenant.slug}/crud/' in h]
        self.assertTrue(edicion, "La navbar del admin debe incluir 'Edición'")
        self.assertTrue(
            all("?tab=carta_publica" not in h for h in edicion),
            f"El enlace Edición del admin no debe llevar ?tab=carta_publica: {edicion}",
        )
        self.assertIn("Data Análisis", resp.content.decode("utf-8"))

    def test_admin_ve_estructura_admin(self):
        self.login_admin()
        self.activar_sesion()
        resp = self.client.get(self.url_crud(query="?tab=carta"))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["es_admin"])
        self.assertEqual(resp.context["tab"], "carta")
        html = resp.content.decode("utf-8")
        self.assertIn("Carta y Cocina", html)
        self.assertNotIn('data-modo-caja="true"', html)


# ==============================================================================
# b) Operaciones diarias permitidas para caja
# ==============================================================================
class CajaOperacionesPermitidasTests(CartaCajaBaseTestCase):
    def test_carta_rapida_plato_actualiza_campos_sin_tocar_valor(self):
        self.activar_sesion()
        valor_antes = self.plato.valor
        payload = {
            "id": self.plato.id,
            "agotado": True,
            "visible_en_carta": False,
            "nombre_publico": "Lomo nuevo",
            "descripcion": "Nueva descripción",
            "imagen_url": "",
        }
        with patch("Menu.views.notify_chatbot_menu_changed") as mock_notify:
            resp = self.post_json(self.url_carta_rapida_plato(), payload)

        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])

        self.plato.refresh_from_db()
        self.assertTrue(self.plato.agotado)
        self.assertFalse(self.plato.visible_en_carta)
        self.assertEqual(self.plato.nombre_publico, "Lomo nuevo")
        self.assertEqual(self.plato.descripcion, "Nueva descripción")
        self.assertEqual(self.plato.imagen_url, "")
        # Valor estrictamente intacto
        self.assertEqual(self.plato.valor, valor_antes)
        self.assertEqual(self.plato.valor, Decimal("8900.00"))
        # El nombre POS no se toca desde carta rápida
        self.assertEqual(self.plato.nombre, "Lomo de cerdo")
        mock_notify.assert_called_once()

    def test_carta_rapida_menu_actualiza_campos_sin_tocar_precio(self):
        self.activar_sesion()
        precio_antes = self.menu.precio_menus
        payload = {
            "id": self.menu.id,
            "agotado": True,
            "visible_en_carta": False,
            "descripcion": "Desc combo nueva",
            "imagen_url": "",
        }
        with patch("Menu.views.notify_chatbot_menu_changed") as mock_notify:
            resp = self.post_json(self.url_carta_rapida_menu(), payload)

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])

        self.menu.refresh_from_db()
        self.assertTrue(self.menu.agotado)
        self.assertFalse(self.menu.visible_en_carta)
        self.assertEqual(self.menu.descripcion, "Desc combo nueva")
        self.assertEqual(self.menu.imagen_url, "")
        self.assertEqual(self.menu.precio_menus, precio_antes)
        self.assertEqual(self.menu.precio_menus, Decimal("6500.00"))
        mock_notify.assert_called_once()

    def test_toggle_plato_visible_carta(self):
        self.activar_sesion()
        self.assertTrue(self.plato.visible_en_carta)
        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.post_json(self.url_toggle_plato_visible(), {"id": self.plato.id})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["visible_en_carta"])
        self.plato.refresh_from_db()
        self.assertFalse(self.plato.visible_en_carta)

        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp2 = self.post_json(self.url_toggle_plato_visible(), {"id": self.plato.id})
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["visible_en_carta"])
        self.plato.refresh_from_db()
        self.assertTrue(self.plato.visible_en_carta)

    def test_toggle_plato_activo_archiva_y_reactiva(self):
        self.activar_sesion()
        # Archivar plato activo
        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.post_json(self.url_toggle_plato_activo(), {"id": self.plato.id})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["activo"])
        self.plato.refresh_from_db()
        self.assertFalse(self.plato.activo)

        # En GET /crud/ el plato pasa a archivados y sale de la carta pública
        ctx = self.client.get(self.url_crud()).context
        self.assertNotIn(self.plato.id, {p.id for p in ctx["platos_carta_publica"]})
        self.assertIn(self.plato.id, {p.id for p in ctx["platos_archivados_carta"]})

        # Reactivar
        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp2 = self.post_json(self.url_toggle_plato_activo(), {"id": self.plato.id})
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["activo"])
        self.plato.refresh_from_db()
        self.assertTrue(self.plato.activo)
        ctx2 = self.client.get(self.url_crud()).context
        self.assertIn(self.plato.id, {p.id for p in ctx2["platos_carta_publica"]})
        self.assertNotIn(self.plato.id, {p.id for p in ctx2["platos_archivados_carta"]})

    def test_toggle_menu_activo_archiva_y_reactiva(self):
        self.activar_sesion()
        # Rechaza GET -> 405
        resp_get = self.client.get(self.url_toggle_menu_activo())
        self.assertEqual(resp_get.status_code, 405)

        # JSON inválido -> 400
        resp_bad = self.client.post(
            self.url_toggle_menu_activo(), data="{not-json", content_type="application/json"
        )
        self.assertEqual(resp_bad.status_code, 400)

        # IDs inválidos -> 400
        for invalido in ({}, {"id": True}, {"id": 0}, {"id": -5}, {"id": ""}):
            with self.subTest(invalido=invalido):
                resp_id = self.post_json(self.url_toggle_menu_activo(), invalido)
                self.assertEqual(resp_id.status_code, 400)

        # Archivar combo
        with patch("Menu.views.notify_chatbot_menu_changed") as mock_notify:
            resp = self.post_json(self.url_toggle_menu_activo(), {"id": self.menu.id})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["activo"])
        self.menu.refresh_from_db()
        self.assertFalse(self.menu.activo)
        self.assertTrue(mock_notify.called)

        ctx = self.client.get(self.url_crud()).context
        self.assertNotIn(self.menu.id, {m.id for m in ctx["menus_carta_publica"]})
        self.assertIn(self.menu.id, {m.id for m in ctx["menus_archivados_carta"]})

        # Reactivar combo
        with patch("Menu.views.notify_chatbot_menu_changed") as mock_notify2:
            resp2 = self.post_json(self.url_toggle_menu_activo(), {"id": self.menu.id})
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["activo"])
        self.menu.refresh_from_db()
        self.assertTrue(self.menu.activo)
        self.assertTrue(mock_notify2.called)
        ctx2 = self.client.get(self.url_crud()).context
        self.assertIn(self.menu.id, {m.id for m in ctx2["menus_carta_publica"]})
        self.assertNotIn(self.menu.id, {m.id for m in ctx2["menus_archivados_carta"]})

    def test_subir_imagen_plato_de_tenant_activo(self):
        self.activar_sesion()
        url_mock = "https://cdn.example.com/subida-plato.webp"
        with patch(
            "Menu.views.upload_image_to_supabase_storage", return_value=url_mock
        ) as mock_upload, patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.client.post(
                self.url_subir_imagen_plato(),
                data={"plato_id": self.plato.id, "imagen": _imagen()},
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])
        self.assertEqual(resp.json()["imagen_url"], url_mock)
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.imagen_url, url_mock)
        mock_upload.assert_called_once()

    def test_subir_imagen_menu_de_tenant_activo(self):
        self.activar_sesion()
        url_mock = "https://cdn.example.com/subida-menu.webp"
        with patch(
            "Menu.views.upload_image_to_supabase_storage", return_value=url_mock
        ) as mock_upload, patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.client.post(
                self.url_subir_imagen_menu(),
                data={"menu_id": self.menu.id, "imagen": _imagen()},
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])
        self.menu.refresh_from_db()
        self.assertEqual(self.menu.imagen_url, url_mock)
        mock_upload.assert_called_once()


# ==============================================================================
# c) Operaciones estrictamente bloqueadas para caja
# ==============================================================================
class CajaOperacionesBloqueadasTests(CartaCajaBaseTestCase):
    def test_carta_rapida_plato_rechaza_valor_igual_o_distinto(self):
        self.activar_sesion()
        for monto in (8900, 12000):
            with self.subTest(monto=monto):
                resp = self.post_json(
                    self.url_carta_rapida_plato(),
                    {"id": self.plato.id, "valor": monto},
                )
                self.assertEqual(resp.status_code, 403, resp.content)
                self.plato.refresh_from_db()
                self.assertEqual(self.plato.valor, Decimal("8900.00"))

    def test_carta_rapida_plato_rechaza_precio_menus(self):
        self.activar_sesion()
        resp = self.post_json(
            self.url_carta_rapida_plato(),
            {"id": self.plato.id, "precio_menus": 5000},
        )
        self.assertEqual(resp.status_code, 403)
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.valor, Decimal("8900.00"))

    def test_carta_rapida_menu_rechaza_precios(self):
        self.activar_sesion()
        for payload in (
            {"id": self.menu.id, "precio_menus": 1234},
            {"id": self.menu.id, "valor": 1234},
        ):
            with self.subTest(payload=payload):
                resp = self.post_json(self.url_carta_rapida_menu(), payload)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.menu.refresh_from_db()
                self.assertEqual(self.menu.precio_menus, Decimal("6500.00"))

    def test_caja_no_puede_subir_imagen_sin_id_mientras_admin_si(self):
        # Caja sin ID -> 400 (evita subidas huérfanas)
        self.activar_sesion()
        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/huerfana.webp",
        ) as mock_upload:
            resp_plato = self.client.post(
                self.url_subir_imagen_plato(), data={"imagen": _imagen()}
            )
            resp_menu = self.client.post(
                self.url_subir_imagen_menu(), data={"imagen": _imagen()}
            )
        self.assertEqual(resp_plato.status_code, 400, resp_plato.content)
        self.assertEqual(resp_menu.status_code, 400, resp_menu.content)
        mock_upload.assert_not_called()

        # Admin sí puede subir imagen huérfana (se firma con el tenant)
        self.login_admin()
        self.activar_sesion()
        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/huerfana-admin.webp",
        ) as mock_upload_admin, patch("Menu.views.notify_chatbot_menu_changed"):
            resp_admin_plato = self.client.post(
                self.url_subir_imagen_plato(), data={"imagen": _imagen()}
            )
            resp_admin_menu = self.client.post(
                self.url_subir_imagen_menu(), data={"imagen": _imagen()}
            )
        self.assertEqual(resp_admin_plato.status_code, 200, resp_admin_plato.content)
        self.assertEqual(resp_admin_menu.status_code, 200, resp_admin_menu.content)
        self.assertEqual(mock_upload_admin.call_count, 2)

    def test_caja_rechazada_en_endpoints_admin_json(self):
        """Todos los endpoints administrativos de escritura/estructura -> 403."""
        self.activar_sesion()
        post_json_urls = [
            self.url("plato/guardar/"),
            self.url("plato/eliminar/"),
            self.url("categoria/guardar/"),
            self.url("categoria/eliminar/"),
            self.url("categoria/reordenar/"),
            self.url("menu/guardar/"),
            self.url("menu/eliminar/"),
            self.url(f"plato/{self.plato.id}/receta/guardar/"),
            self.url(f"plato/{self.plato.id}/price-tiers/guardar/"),
            self.url(f"menu/{self.menu.id}/price-tiers/guardar/"),
        ]
        for url in post_json_urls:
            with self.subTest(url=url):
                resp = self.client.post(
                    url,
                    data=json.dumps({"id": self.plato.id}),
                    content_type="application/json",
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp.status_code, 403, f"{url} -> {resp.status_code}")

        # Endpoints de lectura admin vía AJAX -> 403 JSON
        get_ajax_urls = [
            self.url(f"plato/{self.plato.id}/receta/"),
            self.url(f"plato/{self.plato.id}/price-tiers/"),
            self.url(f"menu/{self.menu.id}/price-tiers/"),
        ]
        for url in get_ajax_urls:
            with self.subTest(url=url):
                resp = self.client.get(
                    url, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
                )
                self.assertEqual(resp.status_code, 403, f"{url} -> {resp.status_code}")

    def test_caja_rechazada_en_vistas_html_admin(self):
        """Vistas HTML de administrador redirigen a /login_admin/ (302)."""
        self.activar_sesion()
        for url in (
            "/inventario/",
            "/cajeros/",
            "/data_analisis/",
            self.url("inventario/"),
            self.url("cajeros/"),
            self.url("analisis/"),
        ):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302, f"{url} -> {resp.status_code}")
                self.assertIn("/login_admin/", resp["Location"])

    def test_caja_rechazada_en_post_html_admin(self):
        """POST no-AJAX a endpoints de admin también queda bloqueado."""
        self.activar_sesion()
        resp = self.client.post(
            self.url("plato/guardar/"),
            data={"nombre": "Hackeado", "valor": "1"},
        )
        self.assertIn(resp.status_code, (302, 403))
        if resp.status_code == 302:
            self.assertIn("/login_admin/", resp["Location"])
        self.assertFalse(Plato.objects.filter(nombre="Hackeado").exists())


# ==============================================================================
# d) Aislamiento multi-tenant estricto
# ==============================================================================
class CajaMultitenantIsolationTests(CartaCajaBaseTestCase):
    def _snapshot_otro(self):
        self.plato_otro.refresh_from_db()
        self.menu_otro.refresh_from_db()
        return {
            "plato": {
                "valor": self.plato_otro.valor,
                "nombre_publico": self.plato_otro.nombre_publico,
                "descripcion": self.plato_otro.descripcion,
                "agotado": self.plato_otro.agotado,
                "visible_en_carta": self.plato_otro.visible_en_carta,
                "activo": self.plato_otro.activo,
                "imagen_url": self.plato_otro.imagen_url,
            },
            "menu": {
                "precio_menus": self.menu_otro.precio_menus,
                "descripcion": self.menu_otro.descripcion,
                "agotado": self.menu_otro.agotado,
                "visible_en_carta": self.menu_otro.visible_en_carta,
                "activo": self.menu_otro.activo,
                "imagen_url": self.menu_otro.imagen_url,
            },
        }

    def _assert_otro_intacto(self, snapshot):
        self.plato_otro.refresh_from_db()
        self.menu_otro.refresh_from_db()
        for campo, valor in snapshot["plato"].items():
            self.assertEqual(getattr(self.plato_otro, campo), valor, f"plato.{campo}")
        for campo, valor in snapshot["menu"].items():
            self.assertEqual(getattr(self.menu_otro, campo), valor, f"menu.{campo}")

    def test_caja_tenant_a_no_puede_ver_crud_de_tenant_b(self):
        self.activar_sesion(self.tenant)
        resp = self.client.get(self.url_crud(tenant=self.otro))
        self.assertIn(resp.status_code, (302, 403))
        if resp.status_code == 200:
            self.fail("La caja de A no puede obtener 200 en el CRUD de B")

    def test_caja_tenant_a_no_modifica_items_de_tenant_b_via_su_slug(self):
        """Usando /r/<tenant_a>/... con IDs de B -> 404 y B intacto."""
        self.activar_sesion(self.tenant)
        snapshot = self._snapshot_otro()

        # carta_rapida_plato / menu
        resp_plato = self.post_json(
            self.url_carta_rapida_plato(self.tenant),
            {"id": self.plato_otro.id, "agotado": True, "descripcion": "hack"},
        )
        self.assertEqual(resp_plato.status_code, 404)

        resp_menu = self.post_json(
            self.url_carta_rapida_menu(self.tenant),
            {"id": self.menu_otro.id, "agotado": True, "descripcion": "hack"},
        )
        self.assertEqual(resp_menu.status_code, 404)

        # toggles
        self.assertEqual(
            self.post_json(
                self.url_toggle_plato_activo(self.tenant), {"id": self.plato_otro.id}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.post_json(
                self.url_toggle_menu_activo(self.tenant), {"id": self.menu_otro.id}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.post_json(
                self.url_toggle_plato_visible(self.tenant), {"id": self.plato_otro.id}
            ).status_code,
            404,
        )

        # subir imagen con IDs de B -> 404
        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/hack.webp",
        ) as mock_upload:
            resp_img_plato = self.client.post(
                self.url_subir_imagen_plato(self.tenant),
                data={"plato_id": self.plato_otro.id, "imagen": _imagen()},
            )
            resp_img_menu = self.client.post(
                self.url_subir_imagen_menu(self.tenant),
                data={"menu_id": self.menu_otro.id, "imagen": _imagen()},
            )
        self.assertEqual(resp_img_plato.status_code, 404)
        self.assertEqual(resp_img_menu.status_code, 404)
        mock_upload.assert_not_called()

        self._assert_otro_intacto(snapshot)

    def test_caja_tenant_a_no_modifica_items_de_tenant_b_via_slug_ajeno(self):
        """Usando /r/<tenant_b>/... con la sesión de A -> 403/redirect y B intacto."""
        self.activar_sesion(self.tenant)
        snapshot = self._snapshot_otro()

        # CRUD del slug ajeno
        resp_crud = self.client.get(self.url_crud(tenant=self.otro))
        self.assertIn(resp_crud.status_code, (302, 403))

        # Toggles y carta rápida contra el slug ajeno
        casos = [
            ("POST", self.url_carta_rapida_plato(self.otro), {"id": self.plato_otro.id, "agotado": True}),
            ("POST", self.url_carta_rapida_menu(self.otro), {"id": self.menu_otro.id, "agotado": True}),
            ("POST", self.url_toggle_plato_activo(self.otro), {"id": self.plato_otro.id}),
            ("POST", self.url_toggle_menu_activo(self.otro), {"id": self.menu_otro.id}),
            ("POST", self.url_toggle_plato_visible(self.otro), {"id": self.plato_otro.id}),
        ]
        for method, url, payload in casos:
            with self.subTest(url=url):
                resp = self.post_json(url, payload)
                self.assertIn(
                    resp.status_code,
                    (302, 403),
                    f"{url} respondió {resp.status_code}",
                )

        # Subidas de imagen contra slug ajeno
        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/hack.webp",
        ) as mock_upload:
            resp_img_plato = self.client.post(
                self.url_subir_imagen_plato(self.otro),
                data={"plato_id": self.plato_otro.id, "imagen": _imagen()},
            )
            resp_img_menu = self.client.post(
                self.url_subir_imagen_menu(self.otro),
                data={"menu_id": self.menu_otro.id, "imagen": _imagen()},
            )
        for resp in (resp_img_plato, resp_img_menu):
            self.assertIn(resp.status_code, (302, 403))
        mock_upload.assert_not_called()

        self._assert_otro_intacto(snapshot)

    def test_caja_tenant_a_si_opera_su_propio_tenant(self):
        """Control positivo: el aislamiento no rompe la operación legítima."""
        self.activar_sesion(self.tenant)
        resp = self.post_json(
            self.url_carta_rapida_plato(self.tenant),
            {"id": self.plato.id, "agotado": True},
        )
        self.assertEqual(resp.status_code, 200)
        self.plato.refresh_from_db()
        self.assertTrue(self.plato.agotado)


# ==============================================================================
# e) Anónimos y no-staff sin sesión de restaurante
# ==============================================================================
class SinSesionRestauranteTests(CartaCajaBaseTestCase):
    def test_anonimo_options_crud_204_sin_fuga_html(self):
        """
        Un OPTIONS anónimo NUNCA debe invocar la vista: antes devolvía el HTML
        completo de /crud/ (incluidos platos ocultos) a un cliente sin sesión.
        """
        for url in (self.url_crud(), "/crud/"):
            with self.subTest(url=url):
                resp = self.client.options(url)
                self.assertEqual(resp.status_code, 204, f"{url} -> {resp.status_code}")
                cuerpo = resp.content.decode("utf-8")
                self.assertEqual(cuerpo, "", f"OPTIONS {url} no debe filtrar HTML")
                for fuga in ("Lomo de cerdo", "Plato oculto", "<script", "carta-fotos-root"):
                    self.assertNotIn(fuga, cuerpo, f"OPTIONS {url} filtró {fuga}!")

    def test_anonimo_get_crud_redirige_a_login_restaurante(self):
        for url in (self.url_crud(), "/crud/"):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 302, f"{url} -> {resp.status_code}")
                self.assertIn("/login_restaurante/", resp["Location"])

    def test_no_staff_sin_restaurante_en_sesion_redirige(self):
        self.login_non_staff()
        # Sin restaurante_id en sesión -> el middleware no resuelve tenant de sesión
        resp = self.client.get("/crud/")
        self.assertEqual(resp.status_code, 302, resp.status_code)
        self.assertIn("/login_restaurante/", resp["Location"])

    def test_anonimo_post_operaciones_carta_403_json(self):
        enlaces = [
            (self.url_carta_rapida_plato(), {"id": self.plato.id, "agotado": True}),
            (self.url_carta_rapida_menu(), {"id": self.menu.id, "agotado": True}),
            (self.url_toggle_plato_activo(), {"id": self.plato.id}),
            (self.url_toggle_menu_activo(), {"id": self.menu.id}),
            (self.url_toggle_plato_visible(), {"id": self.plato.id}),
        ]
        for url, payload in enlaces:
            with self.subTest(url=url):
                resp = self.post_json(url, payload)
                self.assertEqual(resp.status_code, 403, f"{url} -> {resp.status_code}")
                self.assertFalse(resp.json()["success"])

        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/anom.webp",
        ) as mock_upload:
            resp_img_plato = self.client.post(
                self.url_subir_imagen_plato(),
                data={"plato_id": self.plato.id, "imagen": _imagen()},
            )
            resp_img_menu = self.client.post(
                self.url_subir_imagen_menu(),
                data={"menu_id": self.menu.id, "imagen": _imagen()},
            )
        for resp in (resp_img_plato, resp_img_menu):
            self.assertEqual(resp.status_code, 403, resp.content)
            self.assertFalse(resp.json()["success"])
        mock_upload.assert_not_called()

    def test_no_staff_sin_restaurante_post_operaciones_carta_403_json(self):
        self.login_non_staff()
        enlaces = [
            (self.url_carta_rapida_plato(), {"id": self.plato.id, "agotado": True}),
            (self.url_carta_rapida_menu(), {"id": self.menu.id, "agotado": True}),
            (self.url_toggle_plato_activo(), {"id": self.plato.id}),
            (self.url_toggle_menu_activo(), {"id": self.menu.id}),
            (self.url_toggle_plato_visible(), {"id": self.plato.id}),
        ]
        for url, payload in enlaces:
            with self.subTest(url=url):
                resp = self.post_json(url, payload)
                self.assertEqual(resp.status_code, 403, f"{url} -> {resp.status_code}")
                self.assertFalse(resp.json()["success"])

        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/anom2.webp",
        ) as mock_upload:
            resp_img_plato = self.client.post(
                self.url_subir_imagen_plato(),
                data={"plato_id": self.plato.id, "imagen": _imagen()},
            )
            resp_img_menu = self.client.post(
                self.url_subir_imagen_menu(),
                data={"menu_id": self.menu.id, "imagen": _imagen()},
            )
        for resp in (resp_img_plato, resp_img_menu):
            self.assertEqual(resp.status_code, 403, resp.content)
            self.assertFalse(resp.json()["success"])
        mock_upload.assert_not_called()


# ==============================================================================
# f) Admin con acceso completo + compatibilidad JS Opera
# ==============================================================================
class AdminAccesoCompletoYJSCompatTests(CartaCajaBaseTestCase):
    def test_admin_conserva_acceso_carta_y_mesas(self):
        self.login_admin()
        self.activar_sesion(self.tenant)
        for query in ("", "?tab=carta", "?tab=carta_publica", "?tab=mesas"):
            with self.subTest(query=query):
                resp = self.client.get(self.url_crud(query=query))
                self.assertEqual(resp.status_code, 200, f"{query} -> {resp.status_code}")
                self.assertTrue(resp.context["es_admin"])

    def test_admin_puede_modificar_precios_en_carta_publica(self):
        self.login_admin()
        self.activar_sesion(self.tenant)
        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp_plato = self.post_json(
                self.url_carta_rapida_plato(),
                {"id": self.plato.id, "valor": 9500},
            )
        self.assertEqual(resp_plato.status_code, 200, resp_plato.content)
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.valor, Decimal("9500.00"))

        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp_menu = self.post_json(
                self.url_carta_rapida_menu(),
                {"id": self.menu.id, "precio_menus": 7200},
            )
        self.assertEqual(resp_menu.status_code, 200, resp_menu.content)
        self.menu.refresh_from_db()
        self.assertEqual(self.menu.precio_menus, Decimal("7200.00"))

    def test_admin_puede_toggle_menu_activo(self):
        self.login_admin()
        self.activar_sesion(self.tenant)
        with patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.post_json(
                self.url_toggle_menu_activo(), {"id": self.menu.id}
            )
        self.assertEqual(resp.status_code, 200)
        self.menu.refresh_from_db()
        self.assertFalse(self.menu.activo)

    def test_admin_ve_input_editable_precio(self):
        self.login_admin()
        self.activar_sesion(self.tenant)
        resp = self.client.get(self.url_crud(query="?tab=carta_publica"))
        html = resp.content.decode("utf-8")
        self.assertIn("carta-input-precio", html)
        self.assertIn('data-es-admin="true"', html)

    def test_scripts_balanceados_en_render_admin_y_caja(self):
        """Todo <script> debe tener su </script> (sin cierres duplicados)."""
        for modo in ("admin", "caja"):
            for query in ("?tab=carta", "?tab=carta_publica", "?tab=mesas"):
                with self.subTest(modo=modo, query=query):
                    self.client.logout()
                    if modo == "admin":
                        self.login_admin()
                    else:
                        self.activar_sesion()
                    resp = self.client.get(self.url_crud(query=query))
                    self.assertEqual(resp.status_code, 200)
                    html = resp.content.decode("utf-8")
                    self.assertEqual(
                        html.count("<script"),
                        html.count("</script>"),
                        f"<script>/</script> desbalanceados en {modo} {query}",
                    )

    def test_carta_nombre_y_solo_admin_renderizados(self):
        """- data-carta-nombre alimenta el confirm() con el nombre real.
        - El precio de solo lectura en Modo Caja es readOnly + data-solo-admin."""
        # Administrador: nombre del ítem en cada tarjeta y precio editable.
        self.login_admin()
        self.activar_sesion(self.tenant)
        html_admin = self.client.get(self.url_crud(query="?tab=carta_publica")).content.decode("utf-8")
        self.assertIn('data-carta-nombre="Lomo de cerdo"', html_admin)
        self.assertIn('data-carta-nombre="Combo Almuerzo"', html_admin)
        self.assertIn('data-carta-nombre="Plato archivado"', html_admin)
        self.assertIn('data-carta-nombre="Combo archivado"', html_admin)
        self.assertNotIn('data-solo-admin="true"', html_admin,
                         "El admin no debe tener el precio bloqueado")

        # Caja: precio readOnly + data-solo-admin="true", nunca editable.
        self.client.logout()
        self.activar_sesion()
        html_caja = self.client.get(self.url_crud()).content.decode("utf-8")
        self.assertIn('data-carta-nombre="Lomo de cerdo"', html_caja)
        self.assertIn('readonly disabled data-solo-admin="true"', html_caja)
        self.assertNotIn('class="carta-input-precio"', html_caja)

    def test_js_protege_tarjeta_contra_habilitar_precio_solo_admin(self):
        """aplicarEdicionTarjeta no debe re-habilitar el precio de solo lectura."""
        self.activar_sesion()
        html = self.client.get(self.url_crud()).content.decode("utf-8")
        self.assertIn('el.getAttribute("data-solo-admin") === "true"', html)
        self.assertIn("el.readOnly === true", html)

    def test_admin_puede_subir_imagen_huerfana(self):
        self.login_admin()
        self.activar_sesion(self.tenant)
        with patch(
            "Menu.views.upload_image_to_supabase_storage",
            return_value="https://cdn.example.com/huerfana.webp",
        ), patch("Menu.views.notify_chatbot_menu_changed"):
            resp = self.client.post(
                self.url_subir_imagen_plato(), data={"imagen": _imagen()}
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])

    def test_scripts_inline_sin_optional_chaining_ni_nullish(self):
        """Opera (versión Chromium antigua) no soporta `?.` ni `??`."""
        self.login_admin()
        self.activar_sesion(self.tenant)
        resp = self.client.get(self.url_crud(query="?tab=carta_publica"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL)
        self.assertTrue(scripts, "La página debe renderizar scripts inline")
        for script in scripts:
            self.assertNotIn("?.", script, "Optional chaining no soportado en Opera")
            self.assertNotIn("??", script, "Nullish coalescing no soportado en Opera")
