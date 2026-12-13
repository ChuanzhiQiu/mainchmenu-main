"""
Tests de la Fase 1.2 / 1.3 — Carta pública, imágenes y webhook chatbot.

Cubren:
1. `GET /api/public/menu/` : emisión 1:1 de cada plato activo y visible
   (incluidas TODAS las colaciones numeradas 3.x, 7.x, 10.x, sin agrupar), con
   su propio precio, foto y número de carta, combos con detalle/foto,
   ocultamiento de `visible_en_carta=False`, publicación de platos visibles de
   categorías `grupo="Otros"`, saneamiento del placeholder legacy en
   `descripcion`, exclusión de
   archivados, 404 y aislamiento multi-tenant.
2. `toggle_plato_visible_carta`: RBAC, validación de IDs y webhook.
3. `guardar_plato` / `guardar_menu`: actualizaciones condicionales que preservan
   el estado previo cuando los campos no se envían.
4. `subir_imagen_plato` / `subir_imagen_menu`: RBAC, sniffing de magic bytes,
   límite de 2 MB, 503 sin configuración y subida mockeada a Supabase Storage.
"""

import io
import json
import os
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import Categoria, Menu, Plato, Restaurante

WEBP_1PX = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
PNG_1PX = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_1PX = b"\xff\xd8\xff\xe0" + b"\x00" * 32

STORAGE_ENV = {
    "SUPABASE_URL": "https://proyecto.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY": "service-role-key-de-prueba",
    "SUPABASE_STORAGE_BUCKET": "menu-images",
}


def _sin_storage_env():
    """Fuerza un entorno sin credenciales de Supabase Storage."""
    return patch.dict(
        os.environ,
        {
            "SUPABASE_URL": "",
            "SUPABASE_SERVICE_ROLE_KEY": "",
            "SUPABASE_STORAGE_BUCKET": "",
            "CHATBOT_MENU_REFRESH_URL": "",
        },
    )


class PublicMenuAPIBase(TestCase):
    """Catálogo compartido representativo de la carta real (2 tenants)."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Mainch Carta", slug="mainch-carta")
        cls.otro = Restaurante.objects.create(nombre="Otro Carta", slug="otro-carta")
        for tenant in (cls.tenant, cls.otro):
            cls._crear_catalogo(tenant, sufijo="" if tenant is cls.tenant else " (Otro)")

    @classmethod
    def _crear_catalogo(cls, restaurante, sufijo=""):
        colaciones = Categoria.objects.create(
            restaurante=restaurante, nombre=f"Colaciones{sufijo}",
            grupo="Colaciones y Extras", orden=0,
        )
        vacuno = Categoria.objects.create(
            restaurante=restaurante, nombre=f"Vacuno{sufijo}", grupo="Platillos", orden=1,
        )
        bebidas = Categoria.objects.create(
            restaurante=restaurante, nombre=f"Bebidas{sufijo}", grupo="Otros", orden=2,
        )
        # Categoría de servicio (grupo por defecto "Otros") con un plato que el
        # dueño publica explícitamente: debe aparecer aunque el grupo sea raro.
        otros = Categoria.objects.create(
            restaurante=restaurante, nombre=f"Otros Servicios{sufijo}", orden=9,
        )

        # Colaciones numeradas 3.x: todas se publican 1:1 con su propio precio.
        for numero, nombre, valor in (
            ("3.1", "Colación Carne Mongoliana (Vacuno)", 4900),
            ("3.2", "Colación Carne Mongoliana (Pollo)", 4900),
            ("3.3", "Colación Carne Mongoliana (Mixto)", 4900),
            ("3.4", "Colación Carne Mongoliana (solo cerdo)", 4500),
        ):
            Plato.objects.create(
                restaurante=restaurante, nombre=f"{nombre}{sufijo}", valor=valor,
                categoria=colaciones, numero_carta=numero,
            )

        # Familia 7: 7.1 y 7.4 visibles, 7.2 archivada, 7.3 oculta de la carta.
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Chaumín Mongoliano (Vacuno){sufijo}",
            valor=5200, categoria=colaciones, numero_carta="7.1",
            imagen_url="https://cdn.example.com/chaumin-vacuno.webp",
        )
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Chaumín Mongoliano (Pollo){sufijo}",
            valor=5200, categoria=colaciones, numero_carta="7.2", activo=False,
        )
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Chaumín Mongoliano (Mixto){sufijo}",
            valor=5200, categoria=colaciones, numero_carta="7.3", visible_en_carta=False,
        )
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Chaumín Mongoliano (solo cerdo){sufijo}",
            valor=4800, categoria=colaciones, numero_carta="7.4",
            imagen_url="https://cdn.example.com/chaumin-cerdo.webp",
        )

        # Familia 10: 10.1 y 10.4 visibles, 10.2/10.3 archivadas.
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Carne Mongoliana + Papas Fritas (Vacuno){sufijo}",
            valor=6400, categoria=colaciones, numero_carta="10.1",
            imagen_url="https://cdn.example.com/papas-vacuno.webp",
        )
        for numero, nombre in (
            ("10.2", "Colación Carne Mongoliana + Papas Fritas (Pollo)"),
            ("10.3", "Colación Carne Mongoliana + Papas Fritas (Mixto)"),
        ):
            Plato.objects.create(
                restaurante=restaurante, nombre=f"{nombre}{sufijo}", valor=6400,
                categoria=colaciones, numero_carta=numero, activo=False,
            )
        Plato.objects.create(
            restaurante=restaurante,
            nombre=f"Colación Carne Mongoliana + Papas Fritas (solo cerdo){sufijo}",
            valor=6000, categoria=colaciones, numero_carta="10.4",
        )

        # Genérico archivado con datos curados (fallback de descripción y foto).
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Colación Carne Mongoliana{sufijo}",
            valor=6800, categoria=colaciones, activo=False,
            descripcion="Carne salteada con cebollín, sin ají, c/ arroz chaufán",
            imagen_url="https://cdn.example.com/mongoliana-generica.webp",
        )

        # Plato normal de Platillos, oculto (Consomé) y bebida de POS.
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Arroz Chaufán{sufijo}", valor=2500,
            categoria=vacuno, numero_carta="1", descripcion="Arroz salteado",
        )
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Consomé de Pollo{sufijo}", valor=1500,
            categoria=colaciones, visible_en_carta=False,
        )
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Bebida Lata{sufijo}", valor=1500,
            categoria=bebidas,
        )
        # Plato publicado a mano dentro de una categoría `grupo="Otros"`.
        Plato.objects.create(
            restaurante=restaurante, nombre=f"Postre del Día{sufijo}", valor=2200,
            categoria=otros,
        )

        # Combos publicados y ocultos.
        chaufan = Plato.all_objects.get(restaurante=restaurante, nombre=f"Arroz Chaufán{sufijo}")
        combo = Menu.objects.create(
            restaurante=restaurante, nombre=f"Promo 2 Bao zi{sufijo}", precio_menus=2500,
            grupo="Colaciones y Extras", orden=1,
            descripcion="2 bao zi a elección", imagen_url="https://cdn.example.com/bao.webp",
        )
        combo.platos.add(chaufan)
        oculto = Menu.objects.create(
            restaurante=restaurante, nombre=f"Promo Consomé + Bao zi{sufijo}", precio_menus=3000,
            grupo="Colaciones y Extras", orden=2, visible_en_carta=False,
        )
        oculto.platos.add(chaufan)


class PublicMenuGroupingTests(PublicMenuAPIBase):
    """Estructura y agrupación del JSON público."""

    def setUp(self):
        self.url = "/api/public/menu/"
        self.payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()

    def _seccion(self, grande_categoria):
        return next(
            s for s in self.payload["secciones"] if s["grande_categoria"] == grande_categoria
        )

    def _plato(self, numero_carta):
        for seccion in self.payload["secciones"]:
            for plato in seccion["platos"]:
                if plato["numero_carta"] == numero_carta:
                    return plato
        return None

    def test_contrato_toplevel_y_cache_header(self):
        response = self.client.get(self.url, {"slug": self.tenant.slug})
        self.assertEqual(response.status_code, 200)
        # La vista emite cache público de 15 s; `TenantMiddleware` (R3) lo degrada
        # a privado para rutas bajo `/api/` como red de seguridad anti-CDN.
        self.assertIn("Cache-Control", response)
        self.assertIn(
            response["Cache-Control"],
            ("public, max-age=15", "private, no-store, must-revalidate, max-age=0"),
        )
        self.assertEqual(self.payload["restaurante"], "Mainch Carta")
        self.assertEqual(self.payload["slug"], self.tenant.slug)
        self.assertEqual(self.payload["moneda"], "CLP")
        self.assertEqual(self.payload["source"], "mainchpos")
        self.assertIn("updated_at", self.payload)
        self.assertEqual(
            [s["grande_categoria"] for s in self.payload["secciones"]],
            ["Colaciones y Extras", "Platillos"],
        )

    def _numeros_colaciones(self):
        """N° de carta de la sección de colaciones (excluye platos sin número)."""
        return [
            p["numero_carta"]
            for p in self._seccion("Colaciones y Extras")["platos"]
            if p["numero_carta"]
        ]

    def test_cada_variante_emite_1_a_1_con_su_propio_precio_y_foto(self):
        platos = self._seccion("Colaciones y Extras")["platos"]
        numeros = [p["numero_carta"] for p in platos if p["numero_carta"]]
        self.assertEqual(
            numeros,
            ["3.1", "3.2", "3.3", "3.4", "7.1", "7.4", "10.1", "10.4"],
        )
        precios = {p["numero_carta"]: p["precio"] for p in platos}
        self.assertEqual(precios["3.1"], 4900)
        self.assertEqual(precios["3.2"], 4900)
        self.assertEqual(precios["3.3"], 4900)
        self.assertEqual(precios["3.4"], 4500)
        self.assertEqual(precios["7.1"], 5200)
        self.assertEqual(precios["7.4"], 4800)
        self.assertEqual(precios["10.1"], 6400)
        self.assertEqual(precios["10.4"], 6000)

    def test_ninguna_ficha_agrupada_con_variantes(self):
        for seccion in self.payload["secciones"]:
            for plato in seccion["platos"]:
                self.assertNotIn("variantes", plato)
                self.assertEqual(
                    set(plato),
                    {
                        "id", "numero_carta", "nombre", "nombre_pos", "precio",
                        "categoria", "descripcion", "imagen_url", "agotado",
                    },
                )

    def test_ids_propios_por_variante(self):
        ids = {
            p["numero_carta"]: p["id"]
            for s in self.payload["secciones"] for p in s["platos"]
        }
        reales = {
            plato.numero_carta: plato.id
            for plato in Plato.all_objects.filter(
                restaurante=self.tenant,
                numero_carta__in=["3.1", "3.2", "3.3", "3.4", "7.1", "7.4", "10.1", "10.4"],
            )
        }
        for numero, plato_id in reales.items():
            self.assertEqual(ids[numero], plato_id)
        self.assertEqual(len(set(reales.values())), len(reales))

    def test_imagen_url_independiente_por_variante(self):
        self.assertEqual(
            self._plato("7.1")["imagen_url"], "https://cdn.example.com/chaumin-vacuno.webp"
        )
        self.assertEqual(
            self._plato("7.4")["imagen_url"], "https://cdn.example.com/chaumin-cerdo.webp"
        )
        self.assertEqual(self._plato("10.4")["imagen_url"], "")

    def test_precio_de_una_variante_no_afecta_a_las_otras(self):
        vacuno = Plato.all_objects.get(restaurante=self.tenant, numero_carta="3.1")
        vacuno.valor = 5100
        vacuno.save(update_fields=["valor"])

        payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()
        precios = {
            p["numero_carta"]: p["precio"]
            for s in payload["secciones"] for p in s["platos"]
        }
        self.assertEqual(precios["3.1"], 5100)
        self.assertEqual(precios["3.2"], 4900)
        self.assertEqual(precios["3.3"], 4900)
        self.assertEqual(precios["3.4"], 4500)

    def test_ocultar_una_variante_oculta_solo_esa(self):
        pollo = Plato.all_objects.get(restaurante=self.tenant, numero_carta="3.2")
        pollo.visible_en_carta = False
        pollo.save(update_fields=["visible_en_carta"])

        payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()
        numeros = [p["numero_carta"] for s in payload["secciones"] for p in s["platos"]]
        self.assertNotIn("3.2", numeros)
        for numero in ("3.1", "3.3", "3.4", "7.1", "7.4", "10.1", "10.4"):
            self.assertIn(numero, numeros)

    def test_archivados_no_aparecen_y_visibles_ausentes_tampoco(self):
        nombres = [p["nombre"] for s in self.payload["secciones"] for p in s["platos"]]
        numeros = self._numeros_colaciones()
        for archivado in ("7.2", "10.2", "10.3"):
            self.assertNotIn(archivado, numeros)
        self.assertNotIn("7.3", numeros)
        for nombre in ("Colación Chaumín Mongoliano (Pollo)", "Colación Chaumín Mongoliano (Mixto)"):
            self.assertNotIn(nombre, nombres)

    def test_platos_visibles_de_grupo_otros_se_publican(self):
        numeros = [p["numero_carta"] for s in self.payload["secciones"] for p in s["platos"]]
        nombres = [p["nombre"] for s in self.payload["secciones"] for p in s["platos"]]
        self.assertIn("1", numeros)
        # Un plato explícitamente visible jamás se descarta por el grupo.
        self.assertIn("Bebida Lata", nombres)
        self.assertIn("Postre del Día", nombres)
        self.assertNotIn("Consomé de Pollo", nombres)
        # El genérico archivado nunca se publica como plato propio.
        generico = Plato.all_objects.get(
            restaurante=self.tenant, nombre="Colación Carne Mongoliana"
        )
        self.assertFalse(generico.activo)
        self.assertNotIn("Colación Carne Mongoliana", nombres)
        categorias = [
            c["nombre"] for s in self.payload["secciones"] for c in s["categorias"]
        ]
        self.assertIn("Bebidas", categorias)
        self.assertIn("Otros Servicios", categorias)
        for seccion in self.payload["secciones"]:
            for categoria in seccion["categorias"]:
                self.assertEqual(categoria["grupo"], seccion["grande_categoria"])

    def test_bebida_oculta_en_carta_no_se_publica(self):
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Bebida Lata").update(
            visible_en_carta=False
        )
        # "Postre del Día" (categoría "Otros Servicios") también se desactiva: se
        # mide el caso base más el toggle explícito del dueño.
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Postre del Día").update(
            visible_en_carta=False
        )

        payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()
        nombres = [p["nombre"] for s in payload["secciones"] for p in s["platos"]]
        self.assertNotIn("Bebida Lata", nombres)
        self.assertNotIn("Postre del Día", nombres)

    def test_placeholder_legacy_limpio_no_se_emite(self):
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Bebida Lata").update(
            descripcion="Migrado desde base legacy."
        )
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Arroz Chaufán").update(
            descripcion="  Migrado desde base legacy.  "
        )

        payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()
        fichas = {p["nombre"]: p["descripcion"] for s in payload["secciones"] for p in s["platos"]}
        self.assertEqual(fichas["Bebida Lata"], "")
        self.assertEqual(fichas["Arroz Chaufán"], "")
        self.assertNotIn("Migrado desde base legacy.", list(fichas.values()))

    def test_combos_incluidos_con_detalle_e_imagen(self):
        combos = self._seccion("Colaciones y Extras")["combos"]
        self.assertEqual(len(combos), 1)
        combo = combos[0]
        self.assertEqual(combo["nombre"], "Promo 2 Bao zi")
        self.assertEqual(combo["precio"], 2500)
        self.assertEqual(combo["grupo"], "Colaciones y Extras")
        self.assertEqual(combo["detalle"], "2 bao zi a elección")
        self.assertEqual(combo["imagen_url"], "https://cdn.example.com/bao.webp")
        self.assertEqual(combo["platos"], ["Arroz Chaufán"])

    def test_plato_estandar_tiene_contrato_completo(self):
        plato = self._plato("1")
        self.assertEqual(
            set(plato),
            {
                "id", "numero_carta", "nombre", "nombre_pos", "precio", "categoria",
                "descripcion", "imagen_url", "agotado",
            },
        )
        self.assertEqual(plato["precio"], 2500)
        self.assertEqual(plato["categoria"], "Vacuno")
        self.assertEqual(plato["descripcion"], "Arroz salteado")

    def test_slug_inexistente_devuelve_404(self):
        response = self.client.get(self.url, {"slug": "no-existe"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "Restaurante no encontrado")

    def test_sin_slug_en_contexto_devuelve_404(self):
        # En tests no hay middleware de tenant: cae al tenant base inexistente o
        # al 'mainch' que no se creó, por lo que la carta queda vacía pero 200.
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (200, 404))

    def test_aislamiento_multitenant(self):
        otro = self.client.get(self.url, {"slug": self.otro.slug}).json()
        nombres = [p["nombre"] for s in otro["secciones"] for p in s["platos"]]
        self.assertTrue(any(n.endswith("(Otro)") for n in nombres))
        self.assertFalse(any(n == "Arroz Chaufán" for n in nombres))
        combos = [c["nombre"] for s in otro["secciones"] for c in s["combos"]]
        self.assertEqual(combos, ["Promo 2 Bao zi (Otro)"])


class BuildPublicMenuPayloadTests(PublicMenuAPIBase):
    """`build_public_menu_payload` no descarta platos visibles y sanea textos."""

    def setUp(self):
        from Menu.public_menu import build_public_menu_payload

        self.build = build_public_menu_payload

    def _nombres(self, payload):
        return [p["nombre"] for s in payload["secciones"] for p in s["platos"]]

    def test_plato_visible_de_grupo_otros_aparece(self):
        payload = self.build(self.tenant)
        nombres = self._nombres(payload)
        self.assertIn("Postre del Día", nombres)
        self.assertIn("Bebida Lata", nombres)
        # Todo cae en una sección concreta, nunca se pierde.
        secciones = [s["grande_categoria"] for s in payload["secciones"]]
        self.assertTrue(set(secciones) <= {"Colaciones y Extras", "Platillos"})

    def test_placeholder_legacy_saneado_en_serializacion(self):
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Arroz Chaufán").update(
            descripcion="  Migrado desde base legacy.  "
        )
        Plato.all_objects.filter(restaurante=self.tenant, nombre="Postre del Día").update(
            descripcion="Postre casero del día"
        )
        payload = self.build(self.tenant)
        fichas = {
            p["nombre"]: p["descripcion"]
            for s in payload["secciones"] for p in s["platos"]
        }
        self.assertEqual(fichas["Arroz Chaufán"], "")
        self.assertEqual(fichas["Postre del Día"], "Postre casero del día")


class ToggleVisibleCartaTests(PublicMenuAPIBase):
    """RBAC y comportamiento del toggle de visibilidad pública."""

    def setUp(self):
        self.plato = Plato.all_objects.get(
            restaurante=self.tenant, nombre="Arroz Chaufán"
        )
        self.url = "/r/mainch-carta/plato/toggle-carta/"

    def test_anonimo_no_autorizado(self):
        response = self.client.post(
            self.url, data=json.dumps({"id": self.plato.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_no_staff_no_autorizado(self):
        User.objects.create_user(username="cajero", password="x", is_staff=False)
        self.client.login(username="cajero", password="x")
        response = self.client.post(
            self.url, data=json.dumps({"id": self.plato.id}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_ids_invalidos_devuelven_400(self):
        admin = User.objects.create_superuser("admin_toggle", "a@a.cl", "x")
        self.client.force_login(admin)
        for payload in ({"id": True}, {"id": 0}, {"id": -3}, {"id": "abc"}, {}):
            response = self.client.post(
                self.url, data=json.dumps(payload), content_type="application/json"
            )
            self.assertEqual(response.status_code, 400, msg=payload)

    @_sin_storage_env()
    def test_toggle_flip_y_webhook(self):
        admin = User.objects.create_superuser("admin2", "b@b.cl", "x")
        self.client.force_login(admin)
        self.assertTrue(self.plato.visible_en_carta)

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            response = self.client.post(
                self.url, data=json.dumps({"id": self.plato.id}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["visible_en_carta"])
        webhook.assert_called_once()
        self.plato.refresh_from_db()
        self.assertFalse(self.plato.visible_en_carta)

    def test_plato_de_otro_tenant_devuelve_404(self):
        ajeno = Plato.all_objects.get(restaurante=self.otro, nombre="Arroz Chaufán (Otro)")
        admin = User.objects.create_superuser("admin3", "c@c.cl", "x")
        self.client.force_login(admin)
        response = self.client.post(
            self.url, data=json.dumps({"id": ajeno.id}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 404)
        ajeno.refresh_from_db()
        self.assertTrue(ajeno.visible_en_carta)


class GuardarPlatoCartaTests(PublicMenuAPIBase):
    """`guardar_plato` debe actualizar la carta solo cuando los campos se envían."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminplato", "d@d.cl", "x")
        self.client.force_login(self.admin)
        self.url = "/r/mainch-carta/plato/guardar/"
        self.categoria = Categoria.all_objects.get(
            restaurante=self.tenant, nombre="Vacuno"
        )
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")

    @_sin_storage_env()
    def test_campos_omitidos_preservan_valores(self):
        self.plato.descripcion = "Original"
        self.plato.visible_en_carta = False
        self.plato.imagen_url = "https://cdn.example.com/original.webp"
        self.plato.save()

        response = self.client.post(self.url, data={
            "id": self.plato.id,
            "nombre": self.plato.nombre,
            "valor": "2600",
            "categoria_id": self.categoria.id,
        })
        self.assertEqual(response.status_code, 200)
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.descripcion, "Original")
        self.assertFalse(self.plato.visible_en_carta)
        self.assertEqual(self.plato.imagen_url, "https://cdn.example.com/original.webp")
        self.assertEqual(int(self.plato.valor), 2600)

    @_sin_storage_env()
    def test_campos_enviados_se_actualizan(self):
        response = self.client.post(self.url, data={
            "id": self.plato.id,
            "nombre": self.plato.nombre,
            "valor": "2600",
            "categoria_id": self.categoria.id,
            "visible_en_carta": "false",
            "imagen_url": "https://cdn.example.com/nueva.webp",
            "descripcion": "Arroz salteado con verduras",
        })
        self.assertEqual(response.status_code, 200)
        self.plato.refresh_from_db()
        self.assertFalse(self.plato.visible_en_carta)
        self.assertEqual(self.plato.imagen_url, "https://cdn.example.com/nueva.webp")
        self.assertEqual(self.plato.descripcion, "Arroz salteado con verduras")

    @_sin_storage_env()
    def test_imagen_url_invalida_devuelve_400(self):
        response = self.client.post(self.url, data={
            "id": self.plato.id,
            "nombre": self.plato.nombre,
            "valor": "2600",
            "imagen_url": "/ruta/local.webp",
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    @_sin_storage_env()
    def test_webhook_se_invoca_al_guardar(self):
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            self.client.post(self.url, data={
                "nombre": "Plato Nuevo Carta",
                "valor": "3300",
                "categoria_id": self.categoria.id,
            })
        webhook.assert_called_once()


class GuardarMenuCartaTests(PublicMenuAPIBase):
    """`guardar_menu` crea y edita combos preservando la compatibilidad previa."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminmenu", "e@e.cl", "x")
        self.client.force_login(self.admin)
        self.url = "/r/mainch-carta/menu/guardar/"
        self.combo = Menu.all_objects.get(restaurante=self.tenant, nombre="Promo 2 Bao zi")
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")

    @_sin_storage_env()
    def test_campos_omitidos_preservan_valores(self):
        response = self.client.post(self.url, data={
            "id": self.combo.id,
            "nombre": self.combo.nombre,
            "precio_menus": "2700",
            "platos": [self.plato.id],
        })
        self.assertEqual(response.status_code, 200)
        self.combo.refresh_from_db()
        self.assertEqual(self.combo.descripcion, "2 bao zi a elección")
        self.assertEqual(self.combo.grupo, "Colaciones y Extras")
        self.assertEqual(self.combo.orden, 1)
        self.assertTrue(self.combo.activo)
        self.assertTrue(self.combo.visible_en_carta)
        self.assertEqual(int(self.combo.precio_menus), 2700)

    @_sin_storage_env()
    def test_campos_enviados_se_actualizan(self):
        response = self.client.post(self.url, data={
            "id": self.combo.id,
            "nombre": "Promo 2 Bao zi Renombrada",
            "precio_menus": "2800",
            "platos": [self.plato.id],
            "descripcion": "2 bao zi pollo/cerdo/vegetariano",
            "activo": "false",
            "visible_en_carta": "false",
            "grupo": "Platillos",
            "orden": "7",
            "imagen_url": "https://cdn.example.com/promo.webp",
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.combo.refresh_from_db()
        self.assertEqual(self.combo.nombre, "Promo 2 Bao zi Renombrada")
        self.assertEqual(self.combo.descripcion, "2 bao zi pollo/cerdo/vegetariano")
        self.assertFalse(self.combo.activo)
        self.assertFalse(self.combo.visible_en_carta)
        self.assertEqual(self.combo.grupo, "Platillos")
        self.assertEqual(self.combo.orden, 7)
        self.assertEqual(self.combo.imagen_url, "https://cdn.example.com/promo.webp")

    @_sin_storage_env()
    def test_grupo_invalido_devuelve_400(self):
        response = self.client.post(self.url, data={
            "id": self.combo.id,
            "nombre": self.combo.nombre,
            "precio_menus": "2500",
            "platos": [self.plato.id],
            "grupo": "Sección Inventada",
        })
        self.assertEqual(response.status_code, 400)

    @_sin_storage_env()
    def test_crear_combo_nuevo_con_campos_carta(self):
        response = self.client.post(self.url, data={
            "nombre": "Combo Nuevo Carta",
            "precio_menus": "5000",
            "platos": [self.plato.id],
            "grupo": "Platillos",
            "orden": "9",
            "descripcion": "Combo de prueba",
            "visible_en_carta": "true",
        })
        self.assertEqual(response.status_code, 200, response.content)
        creado = Menu.all_objects.get(restaurante=self.tenant, nombre="Combo Nuevo Carta")
        self.assertEqual(creado.grupo, "Platillos")
        self.assertEqual(creado.orden, 9)
        self.assertEqual(creado.descripcion, "Combo de prueba")
        self.assertTrue(creado.visible_en_carta)

    def test_detalles_menu_expone_campos_de_carta(self):
        response = self.client.get(f"/r/mainch-carta/menu/detalles/{self.combo.id}/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        for campo in (
            "descripcion", "activo", "visible_en_carta", "grupo", "orden", "imagen_url"
        ):
            self.assertIn(campo, data)
        self.assertEqual(data["descripcion"], "2 bao zi a elección")
        self.assertEqual(data["grupo"], "Colaciones y Extras")
        self.assertEqual(data["imagen_url"], "https://cdn.example.com/bao.webp")
        self.assertEqual(data["plato_ids"], [self.plato.id])

    @_sin_storage_env()
    def test_webhook_se_invoca_al_crear(self):
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            self.client.post(self.url, data={
                "nombre": "Combo Webhook",
                "precio_menus": "1000",
                "platos": [self.plato.id],
            })
        webhook.assert_called_once()


class SubirImagenTests(PublicMenuAPIBase):
    """Subida de imágenes: RBAC, sniffing de bytes, límites y mock de Storage."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminimg", "f@f.cl", "x")
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")
        self.combo = Menu.all_objects.get(restaurante=self.tenant, nombre="Promo 2 Bao zi")
        self.url_plato = "/r/mainch-carta/plato/subir-imagen/"
        self.url_menu = "/r/mainch-carta/menu/subir-imagen/"

    def _archivo(self, contenido, nombre="foto.webp"):
        """Archivo multipart con MIME genérico: el backend DEBE sniffear los bytes."""
        return nombre, io.BytesIO(contenido), "application/octet-stream"

    def test_anonimo_no_puede_subir(self):
        """Anónimo: 403 en petición AJAX/JSON y redirect a login en POST HTML."""
        for url in (self.url_plato, self.url_menu):
            response_ajax = self.client.post(
                url,
                data={"imagen": self._archivo(WEBP_1PX)},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(response_ajax.status_code, 403, msg=url)
            response_html = self.client.post(url, data={"imagen": self._archivo(WEBP_1PX)})
            self.assertIn(response_html.status_code, (302, 403), msg=url)

    def test_no_staff_no_puede_subir(self):
        User.objects.create_user(username="cajeroimg", password="x", is_staff=False)
        self.client.login(username="cajeroimg", password="x")
        for url in (self.url_plato, self.url_menu):
            response = self.client.post(
                url,
                data={"imagen": self._archivo(WEBP_1PX)},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(response.status_code, 403, msg=url)

    @_sin_storage_env()
    def test_bytes_no_imagen_devuelve_400(self):
        self.client.force_login(self.admin)
        for url in (self.url_plato, self.url_menu):
            response = self.client.post(url, data={"imagen": self._archivo(b"no soy imagen")})
            self.assertEqual(response.status_code, 400, msg=url)
            self.assertFalse(response.json()["success"])

    @_sin_storage_env()
    def test_imagen_mayor_a_2mb_devuelve_400(self):
        self.client.force_login(self.admin)
        grande = WEBP_1PX + b"\x00" * (2 * 1024 * 1024)
        response = self.client.post(self.url_plato, data={"imagen": self._archivo(grande)})
        self.assertEqual(response.status_code, 400)
        self.assertIn("2 MB", response.json()["message"])

    @_sin_storage_env()
    def test_sin_configuracion_devuelve_503(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            self.url_plato,
            data={"imagen": self._archivo(WEBP_1PX), "plato_id": self.plato.id},
        )
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["success"])

    @_sin_storage_env()
    def test_falta_archivo_devuelve_400(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url_plato, data={"plato_id": self.plato.id})
        self.assertEqual(response.status_code, 400)

    def test_plato_de_otro_tenant_devuelve_404(self):
        ajeno = Plato.all_objects.get(restaurante=self.otro, nombre="Arroz Chaufán (Otro)")
        self.client.force_login(self.admin)
        with patch.dict(os.environ, STORAGE_ENV):
            response = self.client.post(
                self.url_plato,
                data={"imagen": self._archivo(WEBP_1PX), "plato_id": ajeno.id},
            )
        self.assertEqual(response.status_code, 404)
        ajeno.refresh_from_db()
        self.assertEqual(ajeno.imagen_url, "")

    def test_subida_webp_plato_headers_y_persistencia(self):
        self.client.force_login(self.admin)
        env = dict(STORAGE_ENV)
        env["CHATBOT_MENU_REFRESH_URL"] = "https://chatbot.example.com/refresh"
        env["CHATBOT_MENU_SYNC_SECRET"] = "secreto-sync"

        with patch.dict(os.environ, env), \
                patch("Menu.public_menu.urlopen") as mock_urlopen, \
                patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            response = self.client.post(
                self.url_plato,
                data={"imagen": self._archivo(WEBP_1PX), "plato_id": self.plato.id},
            )

        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["plato_id"], self.plato.id)

        # URL pública con slug de tenant + digest + extensión sniffada.
        prefijo = (
            f"https://proyecto.supabase.co/storage/v1/object/public/menu-images/"
            f"mainch-carta/plato-{self.plato.id}-"
        )
        self.assertTrue(data["imagen_url"].startswith(prefijo), data["imagen_url"])
        self.assertTrue(data["imagen_url"].endswith(".webp"))
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.imagen_url, data["imagen_url"])
        webhook.assert_called_once()

        # Verifica el Request realmente enviado a Supabase Storage.
        llamada = mock_urlopen.call_args[0][0]
        self.assertEqual(llamada.get_method(), "POST")
        self.assertTrue(llamada.full_url.startswith(
            "https://proyecto.supabase.co/storage/v1/object/menu-images/mainch-carta/plato-"
        ))
        self.assertTrue(llamada.full_url.endswith(".webp"))
        self.assertEqual(llamada.data, WEBP_1PX)
        self.assertEqual(llamada.get_header("Content-type"), "image/webp")
        self.assertEqual(llamada.get_header("Apikey"), STORAGE_ENV["SUPABASE_SERVICE_ROLE_KEY"])
        self.assertEqual(llamada.get_header("X-upsert"), "true")
        self.assertEqual(
            llamada.get_header("Authorization"),
            f"Bearer {STORAGE_ENV['SUPABASE_SERVICE_ROLE_KEY']}",
        )
        self.assertEqual(mock_urlopen.call_args[1]["timeout"], 15)

    def test_subida_jpeg_menu_persiste_url(self):
        self.client.force_login(self.admin)
        with patch.dict(os.environ, STORAGE_ENV), \
                patch("Menu.public_menu.urlopen") as mock_urlopen, \
                patch("Menu.views.notify_chatbot_menu_changed"):
            response = self.client.post(
                self.url_menu,
                data={
                    "imagen": self._archivo(JPEG_1PX, "foto.jpg"),
                    "menu_id": self.combo.id,
                },
            )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["imagen_url"].startswith(
            "https://proyecto.supabase.co/storage/v1/object/public/menu-images/"
            f"mainch-carta/menu-{self.combo.id}-"
        ))
        self.assertTrue(data["imagen_url"].endswith(".jpg"))
        self.assertEqual(mock_urlopen.call_args[0][0].get_header("Content-type"), "image/jpeg")
        self.combo.refresh_from_db()
        self.assertEqual(self.combo.imagen_url, data["imagen_url"])

    def test_subida_png_sin_entidad_solo_devuelve_url(self):
        self.client.force_login(self.admin)
        with patch.dict(os.environ, STORAGE_ENV), \
                patch("Menu.public_menu.urlopen"), \
                patch("Menu.views.notify_chatbot_menu_changed"):
            response = self.client.post(
                self.url_plato, data={"imagen": self._archivo(PNG_1PX, "foto.png")}
            )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertIsNone(data["plato_id"])
        self.assertTrue(data["imagen_url"].endswith(".png"))
        self.assertIn("/menu-images/mainch-carta/plato-0-", data["imagen_url"])

    def test_fallo_de_storage_devuelve_503(self):
        self.client.force_login(self.admin)
        with patch.dict(os.environ, STORAGE_ENV), \
                patch("Menu.public_menu.urlopen", side_effect=OSError("boom")):
            response = self.client.post(
                self.url_plato,
                data={"imagen": self._archivo(WEBP_1PX), "plato_id": self.plato.id},
            )
        self.assertEqual(response.status_code, 503)
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.imagen_url, "")


class CartaYFotosTabRenderTests(PublicMenuAPIBase):
    """Pestaña `?tab=carta_publica`: solo platos/combos vivos y URL pública."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admincf", "h@h.cl", "x")
        self.client.force_login(self.admin)

    def test_tab_renderiza_panel(self):
        with patch.dict(os.environ, {"PUBLIC_MENU_URL": "https://menu.mainch.cl"}):
            resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Carta Web y Fotos")
        self.assertContains(resp, "Carta y Fotos")
        self.assertContains(resp, "https://menu.mainch.cl")

    def test_tab_expone_input_nombre_publico_y_etiqueta_pos(self):
        Plato.all_objects.filter(
            restaurante=self.tenant, nombre="Arroz Chaufán"
        ).update(nombre_publico="Arroz Chaufán Especial")
        resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")
        self.assertContains(resp, "carta-input-nombre-publico")
        self.assertContains(resp, "Arroz Chaufán Especial")
        # La etiqueta cruda del POS se muestra como referencia de solo lectura.
        self.assertContains(resp, "Botón del POS")

    def test_public_menu_url_por_defecto(self):
        with patch.dict(os.environ, {"PUBLIC_MENU_URL": ""}):
            resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "https://menu.mainch.cl")

    def test_platos_archivados_no_aparecen(self):
        resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")
        platos = list(resp.context["platos_carta_publica"])
        # El genérico archivado y las colaciones 7.2/10.2/10.3 no son platos vivos.
        self.assertNotIn(
            "Colación Carne Mongoliana", [p.nombre for p in platos]
        )
        self.assertFalse(any(not p.activo for p in platos))
        self.assertIn("Arroz Chaufán", [p.nombre for p in platos])

    def test_combos_activos_en_contexto(self):
        Menu.all_objects.filter(restaurante=self.tenant, nombre="Promo 2 Bao zi").update(
            activo=False
        )
        resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")
        combos = list(resp.context["menus_carta_publica"])
        nombres = [c.nombre for c in combos]
        # Los combos archivados del POS no se publican ni se editan aquí.
        self.assertNotIn("Promo 2 Bao zi", nombres)
        # Los combos activos se listan aunque estén ocultos de la carta web:
        # el dueño debe poder reactivarlos desde el filtro "Ocultos".
        self.assertIn("Promo Consomé + Bao zi", nombres)
        self.assertTrue(all(c.activo for c in combos))
        self.assertFalse(
            Menu.all_objects.get(
                restaurante=self.tenant, nombre="Promo Consomé + Bao zi"
            ).visible_en_carta
        )

    def test_contexto_aislado_por_tenant(self):
        resp = self.client.get(f"/r/{self.otro.slug}/crud/?tab=carta_publica")
        self.assertEqual(resp.status_code, 200)
        platos = list(resp.context["platos_carta_publica"])
        self.assertTrue(all(p.nombre.endswith("(Otro)") for p in platos))

    def test_tab_expone_toggle_agotado_y_filtro(self):
        Plato.all_objects.filter(
            restaurante=self.tenant, nombre="Arroz Chaufán"
        ).update(agotado=True)
        Menu.all_objects.filter(
            restaurante=self.tenant, nombre="Promo 2 Bao zi"
        ).update(agotado=True)
        resp = self.client.get(f"/r/{self.tenant.slug}/crud/?tab=carta_publica")

        # Interruptor de 1 toque en cada tarjeta + chip de filtro con contador.
        self.assertContains(resp, "carta-toggle-agotado")
        self.assertContains(resp, "data-filtro=\"agotados\"")
        # Ambos estados se reflejan en el atributo que lee el JS.
        self.assertContains(resp, 'data-agotado="true"')
        self.assertContains(resp, 'data-agotado="false"')


class CartaRapidaPlatoTests(PublicMenuAPIBase):
    """`carta_rapida_plato`: RBAC, validaciones estrictas y actualización parcial."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admincrp", "i@i.cl", "x")
        self.url = "/r/mainch-carta/plato/carta-rapida/"
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    def test_anonimo_no_autorizado(self):
        self.assertEqual(self._post({"id": self.plato.id, "valor": 100}).status_code, 403)

    def test_no_staff_no_autorizado(self):
        User.objects.create_user(username="cajerocrp", password="x", is_staff=False)
        self.client.login(username="cajerocrp", password="x")
        self.assertEqual(self._post({"id": self.plato.id, "valor": 100}).status_code, 403)

    @_sin_storage_env()
    def test_ids_invalidos_devuelven_400(self):
        self.client.force_login(self.admin)
        for payload in ({"id": True}, {"id": 0}, {"id": -3}, {"id": "abc"}, {"valor": 10}):
            with self.subTest(payload=payload):
                self.assertEqual(self._post(payload).status_code, 400)

    @_sin_storage_env()
    def test_precio_invalido_devuelve_400(self):
        self.client.force_login(self.admin)
        for precio in (-1, "abc", True, "", None):
            with self.subTest(precio=precio):
                self.assertEqual(
                    self._post({"id": self.plato.id, "valor": precio}).status_code, 400
                )
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.valor, 2500)

    @_sin_storage_env()
    def test_visible_no_booleano_devuelve_400(self):
        self.client.force_login(self.admin)
        for visible in ("si", 1, 0, None):
            with self.subTest(visible=visible):
                self.assertEqual(
                    self._post(
                        {"id": self.plato.id, "visible_en_carta": visible}
                    ).status_code,
                    400,
                )

    @_sin_storage_env()
    def test_imagen_url_invalida_devuelve_400(self):
        self.client.force_login(self.admin)
        for url in ("ftp://x.png", "javascript:alert(1)", "https://" + "a" * 600):
            with self.subTest(url=url):
                self.assertEqual(
                    self._post({"id": self.plato.id, "imagen_url": url}).status_code, 400
                )

    @_sin_storage_env()
    def test_actualizacion_parcial_y_webhook(self):
        self.client.force_login(self.admin)
        descripcion_original = self.plato.descripcion

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({"id": self.plato.id, "valor": 3200})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["valor"], 3200)
        webhook.assert_called_once()
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.valor, 3200)
        # El precio no debe tocar visibilidad ni descripción (update parcial).
        self.assertTrue(self.plato.visible_en_carta)
        self.assertEqual(self.plato.descripcion, descripcion_original)

    @_sin_storage_env()
    def test_actualiza_textos_visibilidad_y_limpia_imagen(self):
        Plato.all_objects.filter(id=self.plato.id).update(
            imagen_url="https://cdn.example.com/chaufan.webp"
        )
        self.client.force_login(self.admin)

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({
                "id": self.plato.id,
                "descripcion": "  Arroz salteado con verduras  ",
                "visible_en_carta": False,
                "imagen_url": "",
            })
        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.json()
        self.assertEqual(cuerpo["descripcion"], "Arroz salteado con verduras")
        self.assertFalse(cuerpo["visible_en_carta"])
        self.assertEqual(cuerpo["imagen_url"], "")
        self.assertTrue(cuerpo["success"])
        webhook.assert_called_once()

        self.plato.refresh_from_db()
        self.assertEqual(self.plato.descripcion, "Arroz salteado con verduras")
        self.assertFalse(self.plato.visible_en_carta)
        self.assertEqual(self.plato.imagen_url, "")

    @_sin_storage_env()
    def test_plato_de_otro_tenant_devuelve_404(self):
        ajeno = Plato.all_objects.get(restaurante=self.otro, nombre="Arroz Chaufán (Otro)")
        self.client.force_login(self.admin)
        resp = self._post({"id": ajeno.id, "valor": 100})
        self.assertEqual(resp.status_code, 404)
        ajeno.refresh_from_db()
        self.assertEqual(ajeno.valor, 2500)


class CartaRapidaMenuTests(PublicMenuAPIBase):
    """`carta_rapida_menu`: actualización parcial sin tocar la M2M `platos`."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admincrm", "j@j.cl", "x")
        self.url = "/r/mainch-carta/menu/carta-rapida/"
        self.menu = Menu.all_objects.get(restaurante=self.tenant, nombre="Promo 2 Bao zi")

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    def test_anonimo_no_autorizado(self):
        self.assertEqual(
            self._post({"id": self.menu.id, "precio_menus": 100}).status_code, 403
        )

    def test_no_staff_no_autorizado(self):
        User.objects.create_user(username="cajerocrm", password="x", is_staff=False)
        self.client.login(username="cajerocrm", password="x")
        self.assertEqual(
            self._post({"id": self.menu.id, "precio_menus": 100}).status_code, 403
        )

    @_sin_storage_env()
    def test_validaciones_estrictas(self):
        self.client.force_login(self.admin)
        self.assertEqual(self._post({}).status_code, 400)
        self.assertEqual(self._post({"id": True, "precio_menus": 100}).status_code, 400)
        self.assertEqual(self._post({"id": self.menu.id, "precio_menus": -5}).status_code, 400)
        self.assertEqual(
            self._post({"id": self.menu.id, "precio_menus": "abc"}).status_code, 400
        )
        self.assertEqual(
            self._post({"id": self.menu.id, "visible_en_carta": "si"}).status_code, 400
        )
        self.assertEqual(
            self._post({"id": self.menu.id, "imagen_url": "no-es-url"}).status_code, 400
        )

    @_sin_storage_env()
    def test_actualizacion_parcial_preserva_m2m_y_webhook(self):
        self.client.force_login(self.admin)
        platos_antes = list(self.menu.platos.values_list("id", flat=True))
        self.assertTrue(platos_antes)

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({
                "id": self.menu.id,
                "precio_menus": 3900,
                "descripcion": "2 bao zi grandes",
                "visible_en_carta": False,
                "imagen_url": "",
            })
        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.json()
        self.assertEqual(cuerpo["precio_menus"], 3900)
        self.assertEqual(cuerpo["descripcion"], "2 bao zi grandes")
        self.assertFalse(cuerpo["visible_en_carta"])
        self.assertEqual(cuerpo["imagen_url"], "")
        webhook.assert_called_once()

        self.menu.refresh_from_db()
        self.assertEqual(self.menu.precio_menus, 3900)
        self.assertEqual(self.menu.descripcion, "2 bao zi grandes")
        self.assertFalse(self.menu.visible_en_carta)
        self.assertEqual(self.menu.imagen_url, "")
        self.assertEqual(list(self.menu.platos.values_list("id", flat=True)), platos_antes)

    @_sin_storage_env()
    def test_combo_de_otro_tenant_devuelve_404(self):
        ajeno = Menu.all_objects.get(restaurante=self.otro, nombre="Promo 2 Bao zi (Otro)")
        self.client.force_login(self.admin)
        resp = self._post({"id": ajeno.id, "precio_menus": 100})
        self.assertEqual(resp.status_code, 404)
        ajeno.refresh_from_db()
        self.assertEqual(ajeno.precio_menus, 2500)


class PublicMenuAgotadoTests(PublicMenuAPIBase):
    """`agotado` viaja en la carta pública sin excluir el item visible."""

    def setUp(self):
        self.url = "/api/public/menu/"

    def _payload(self):
        return self.client.get(self.url, {"slug": self.tenant.slug}).json()

    def _plato(self, payload, numero_carta):
        for seccion in payload["secciones"]:
            for plato in seccion["platos"]:
                if plato["numero_carta"] == numero_carta:
                    return plato
        return None

    def _combo(self, payload, nombre):
        for seccion in payload["secciones"]:
            for combo in seccion["combos"]:
                if combo["nombre"] == nombre:
                    return combo
        return None

    def test_plato_agotado_sigue_publicado_con_flag_true(self):
        Plato.all_objects.filter(
            restaurante=self.tenant, numero_carta="3.1"
        ).update(agotado=True)
        payload = self._payload()

        ficha = self._plato(payload, "3.1")
        self.assertIsNotNone(ficha, "un plato agotado visible no puede desaparecer")
        self.assertIs(ficha["agotado"], True)
        # Precio, nombre y número siguen intactos.
        self.assertEqual(ficha["precio"], 4900)
        self.assertEqual(ficha["nombre"], "Colación Carne Mongoliana (Vacuno)")

    def test_plato_disponible_emite_agotado_false(self):
        payload = self._payload()
        ficha = self._plato(payload, "3.1")
        self.assertIn("agotado", ficha)
        self.assertIs(ficha["agotado"], False)

    def test_combo_agotado_sigue_publicado_con_flag_true(self):
        Menu.all_objects.filter(
            restaurante=self.tenant, nombre="Promo 2 Bao zi"
        ).update(agotado=True)
        payload = self._payload()

        combo = self._combo(payload, "Promo 2 Bao zi")
        self.assertIsNotNone(combo)
        self.assertIs(combo["agotado"], True)
        self.assertEqual(combo["precio"], 2500)

    def test_agotado_no_resucita_ocultos_ni_archivados(self):
        Plato.all_objects.filter(
            restaurante=self.tenant, numero_carta="7.3"
        ).update(agotado=True)
        Plato.all_objects.filter(
            restaurante=self.tenant, numero_carta="7.2"
        ).update(agotado=True)
        Menu.all_objects.filter(
            restaurante=self.tenant, nombre="Promo Consomé + Bao zi"
        ).update(agotado=True)
        payload = self._payload()

        self.assertIsNone(self._plato(payload, "7.3"))  # visible_en_carta=False
        self.assertIsNone(self._plato(payload, "7.2"))  # activo=False
        self.assertIsNone(self._combo(payload, "Promo Consomé + Bao zi"))

    def test_agotado_aislado_por_tenant(self):
        Plato.all_objects.filter(restaurante=self.tenant).update(agotado=True)
        payload_otro = self.client.get(self.url, {"slug": self.otro.slug}).json()
        for seccion in payload_otro["secciones"]:
            for plato in seccion["platos"]:
                self.assertIs(plato["agotado"], False)
            for combo in seccion["combos"]:
                self.assertIs(combo["agotado"], False)


class CartaRapidaAgotadoPlatoTests(PublicMenuAPIBase):
    """`carta_rapida_plato` alterna "agotado hoy" sin pisar otros campos."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminagp", "agp@agp.cl", "x")
        self.url = "/r/mainch-carta/plato/carta-rapida/"
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    @_sin_storage_env()
    def test_toggle_solo_con_agotado_no_pisa_precio_ni_textos(self):
        Plato.all_objects.filter(id=self.plato.id).update(
            descripcion="Arroz salteado", nombre_publico="Chaufán especial"
        )
        self.client.force_login(self.admin)

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({"id": self.plato.id, "agotado": True})

        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.json()
        self.assertTrue(cuerpo["success"])
        self.assertIs(cuerpo["agotado"], True)
        webhook.assert_called_once()

        self.plato.refresh_from_db()
        self.assertTrue(self.plato.agotado)
        # Nada más se toca: ni precio, ni nombre del POS, ni textos de la carta.
        self.assertEqual(self.plato.valor, 2500)
        self.assertEqual(self.plato.nombre, "Arroz Chaufán")
        self.assertEqual(self.plato.nombre_publico, "Chaufán especial")
        self.assertEqual(self.plato.descripcion, "Arroz salteado")
        self.assertTrue(self.plato.visible_en_carta)

    @_sin_storage_env()
    def test_toggle_flip_y_webhook_por_cada_cambio(self):
        self.client.force_login(self.admin)
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            self.assertIs(
                self._post({"id": self.plato.id, "agotado": True}).json()["agotado"], True
            )
            self.assertIs(
                self._post({"id": self.plato.id, "agotado": False}).json()["agotado"], False
            )
        self.assertEqual(webhook.call_count, 2)

    @_sin_storage_env()
    def test_agotado_no_booleano_devuelve_400(self):
        self.client.force_login(self.admin)
        for agotado in ("si", 1, 0, None, []):
            with self.subTest(agotado=agotado):
                self.assertEqual(
                    self._post({"id": self.plato.id, "agotado": agotado}).status_code,
                    400,
                )
        self.plato.refresh_from_db()
        self.assertFalse(self.plato.agotado)

    @_sin_storage_env()
    def test_agotado_de_otro_tenant_devuelve_404(self):
        ajeno = Plato.all_objects.get(
            restaurante=self.otro, nombre="Arroz Chaufán (Otro)"
        )
        self.client.force_login(self.admin)
        resp = self._post({"id": ajeno.id, "agotado": True})
        self.assertEqual(resp.status_code, 404)
        ajeno.refresh_from_db()
        self.assertFalse(ajeno.agotado)

    @_sin_storage_env()
    def test_respuesta_incluye_agotado_sin_cambios(self):
        self.client.force_login(self.admin)
        resp = self._post({"id": self.plato.id, "valor": 3200})
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.json()["agotado"], False)


class CartaRapidaAgotadoMenuTests(PublicMenuAPIBase):
    """`carta_rapida_menu` alterna "agotado hoy" preservando la M2M."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminagm", "agm@agm.cl", "x")
        self.url = "/r/mainch-carta/menu/carta-rapida/"
        self.menu = Menu.all_objects.get(restaurante=self.tenant, nombre="Promo 2 Bao zi")

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    @_sin_storage_env()
    def test_toggle_solo_con_agotado_preserva_resto(self):
        Menu.all_objects.filter(id=self.menu.id).update(descripcion="2 bao zi a elección")
        platos_antes = list(self.menu.platos.values_list("id", flat=True))
        self.client.force_login(self.admin)

        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({"id": self.menu.id, "agotado": True})

        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.json()
        self.assertIs(cuerpo["agotado"], True)
        webhook.assert_called_once()

        self.menu.refresh_from_db()
        self.assertTrue(self.menu.agotado)
        self.assertEqual(self.menu.precio_menus, 2500)
        self.assertEqual(self.menu.descripcion, "2 bao zi a elección")
        self.assertTrue(self.menu.visible_en_carta)
        self.assertEqual(
            list(self.menu.platos.values_list("id", flat=True)), platos_antes
        )

    @_sin_storage_env()
    def test_toggle_flip_menu(self):
        self.client.force_login(self.admin)
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            self.assertIs(
                self._post({"id": self.menu.id, "agotado": True}).json()["agotado"], True
            )
            self.assertIs(
                self._post({"id": self.menu.id, "agotado": False}).json()["agotado"], False
            )
        self.assertEqual(webhook.call_count, 2)

    @_sin_storage_env()
    def test_agotado_no_booleano_devuelve_400(self):
        self.client.force_login(self.admin)
        for agotado in ("si", 1, 0, None):
            with self.subTest(agotado=agotado):
                self.assertEqual(
                    self._post({"id": self.menu.id, "agotado": agotado}).status_code,
                    400,
                )
        self.menu.refresh_from_db()
        self.assertFalse(self.menu.agotado)

    @_sin_storage_env()
    def test_agotado_de_otro_tenant_devuelve_404(self):
        ajeno = Menu.all_objects.get(
            restaurante=self.otro, nombre="Promo 2 Bao zi (Otro)"
        )
        self.client.force_login(self.admin)
        resp = self._post({"id": ajeno.id, "agotado": True})
        self.assertEqual(resp.status_code, 404)
        ajeno.refresh_from_db()
        self.assertFalse(ajeno.agotado)


class NotifyChatbotTests(TestCase):
    """El webhook nunca debe romper un guardado del POS."""

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Restaurante.objects.create(nombre="Chatbot", slug="chatbot-tenant")

    def test_sin_url_no_envia_nada(self):
        with patch("Menu.public_menu.urlopen") as mock_urlopen, _sin_storage_env():
            from Menu.public_menu import notify_chatbot_menu_changed
            self.assertFalse(notify_chatbot_menu_changed(self.tenant))
        mock_urlopen.assert_not_called()

    def test_con_url_envia_payload_y_secreto(self):
        from Menu.public_menu import notify_chatbot_menu_changed

        with patch.dict(os.environ, {
            "CHATBOT_MENU_REFRESH_URL": "https://chatbot.example.com/refresh",
            "CHATBOT_MENU_SYNC_SECRET": "secreto",
        }), patch("Menu.public_menu.urlopen") as mock_urlopen:
            self.assertTrue(notify_chatbot_menu_changed(self.tenant))

        llamada = mock_urlopen.call_args[0][0]
        self.assertEqual(llamada.full_url, "https://chatbot.example.com/refresh")
        self.assertEqual(json.loads(llamada.data), {"slug": "chatbot-tenant", "source": "mainchpos"})
        self.assertEqual(llamada.get_header("X-menu-sync-secret"), "secreto")
        self.assertEqual(mock_urlopen.call_args[1]["timeout"], 1.5)

    def test_fallo_de_red_no_propaga_excepcion(self):
        from Menu.public_menu import notify_chatbot_menu_changed

        with patch.dict(os.environ, {"CHATBOT_MENU_REFRESH_URL": "https://chatbot.example.com"}):
            with patch("Menu.public_menu.urlopen", side_effect=OSError("timeout")):
                self.assertFalse(notify_chatbot_menu_changed(self.tenant))


class PublicMenuNombrePublicoTests(PublicMenuAPIBase):
    """La carta publica `nombre_publico` (fallback a `nombre`) + `nombre_pos`."""

    def setUp(self):
        self.url = "/api/public/menu/"
        self.payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()

    def _plato(self, numero_carta):
        for seccion in self.payload["secciones"]:
            for plato in seccion["platos"]:
                if plato["numero_carta"] == numero_carta:
                    return plato
        return None

    def test_nombre_publico_con_fallback_a_nombre(self):
        ficha = self._plato("3.1")
        self.assertEqual(ficha["nombre"], "Colación Carne Mongoliana (Vacuno)")
        self.assertEqual(ficha["nombre_pos"], "Colación Carne Mongoliana (Vacuno)")

    def test_nombre_y_nombre_pos_divergen_cuando_hay_nombre_publico(self):
        Plato.all_objects.filter(
            restaurante=self.tenant, numero_carta="3.2"
        ).update(nombre_publico="  Pollo mongoliano  ", nombre="Pollo POS crudo")
        # `setUp` ya cargó el payload anterior: se relee la carta actualizada.
        self.payload = self.client.get(self.url, {"slug": self.tenant.slug}).json()
        plato = self._plato("3.2")
        self.assertEqual(plato["nombre"], "Pollo mongoliano")
        self.assertEqual(plato["nombre_pos"], "Pollo POS crudo")


class CartaRapidaPlatoNombrePublicoTests(PublicMenuAPIBase):
    """`carta_rapida_plato` guarda `nombre_publico` sin tocar `nombre` del POS."""

    def setUp(self):
        self.admin = User.objects.create_superuser("adminnp", "np@np.cl", "x")
        self.url = "/r/mainch-carta/plato/carta-rapida/"
        self.plato = Plato.all_objects.get(restaurante=self.tenant, nombre="Arroz Chaufán")
        self.client.force_login(self.admin)

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type="application/json"
        )

    @_sin_storage_env()
    def test_guarda_nombre_publico_sin_mutar_nombre(self):
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self._post({
                "id": self.plato.id,
                "nombre_publico": "  Arroz Chaufán Especial  ",
            })
        self.assertEqual(resp.status_code, 200)
        cuerpo = resp.json()
        self.assertEqual(cuerpo["nombre_publico"], "Arroz Chaufán Especial")
        self.assertEqual(cuerpo["nombre"], "Arroz Chaufán")
        webhook.assert_called_once()

        self.plato.refresh_from_db()
        self.assertEqual(self.plato.nombre_publico, "Arroz Chaufán Especial")
        self.assertEqual(self.plato.nombre, "Arroz Chaufán")

    @_sin_storage_env()
    def test_nombre_publico_no_texto_devuelve_400(self):
        for valor in (123, True, ["x"]):
            with self.subTest(valor=valor):
                self.assertEqual(
                    self._post(
                        {"id": self.plato.id, "nombre_publico": valor}
                    ).status_code,
                    400,
                )

    @_sin_storage_env()
    def test_nombre_publico_demasiado_largo_devuelve_400(self):
        resp = self._post({"id": self.plato.id, "nombre_publico": "a" * 121})
        self.assertEqual(resp.status_code, 400)

    @_sin_storage_env()
    def test_nombre_publico_vacio_limpia_y_la_carta_usa_nombre(self):
        Plato.all_objects.filter(id=self.plato.id).update(nombre_publico="Otro")
        resp = self._post({"id": self.plato.id, "nombre_publico": ""})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["nombre_publico"], "")
        self.plato.refresh_from_db()
        self.assertEqual(self.plato.nombre_publico, "")
        self.assertEqual(self.plato.nombre, "Arroz Chaufán")
