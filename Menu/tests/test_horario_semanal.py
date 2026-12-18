"""
Tests del horario semanal configurable (`Restaurante.horario_semanal`).

Cubren:
1. `validar_y_normalizar_horario_semanal`: forma exacta 7 claves "0".."6",
   día cerrado normaliza horas a None, rechazo de basura.
2. Carta pública: `horario_semanal` en el payload (None sin configurar, JSON
   corrupto degrada a None, normalizado tras guardar).
3. `POST /api/configuracion/horario/`: RBAC admin, 405, validación 400 sin
   sobrescribir, persistencia + webhook, aislamiento multi-tenant.
4. `configuracion_general_view`: sanitización de `tab` y flag configurado.
"""

import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from Menu.models import PerfilAdministrador, Restaurante
from Menu.public_menu import (
    obtener_horario_semanal_publico,
    validar_y_normalizar_horario_semanal,
)

CERRADO = {"abierto": False, "apertura": None, "cierre": None}


def _horario_valido(abierto_lunes=True):
    horario = {str(k): dict(CERRADO) for k in range(7)}
    if abierto_lunes:
        horario["0"] = {"abierto": True, "apertura": "09:30", "cierre": "23:00"}
    horario["6"] = {"abierto": True, "apertura": "12:00", "cierre": "16:15"}
    return horario


class ValidarHorarioSemanalTests(TestCase):
    def test_valido_7_dias_normalizado(self):
        horario = _horario_valido()
        horario["1"] = {"abierto": False, "apertura": "08:00", "cierre": "09:00"}
        resultado = validar_y_normalizar_horario_semanal(horario)
        self.assertEqual(set(resultado.keys()), {str(k) for k in range(7)})
        self.assertEqual(resultado["1"], CERRADO)
        self.assertEqual(resultado["0"]["apertura"], "09:30")

    def test_7_dias_cerrados_es_valido(self):
        horario = {str(k): dict(CERRADO) for k in range(7)}
        resultado = validar_y_normalizar_horario_semanal(horario)
        self.assertTrue(all(not v["abierto"] for v in resultado.values()))

    def test_rechaza_estructuras_invalidas(self):
        base = _horario_valido()
        sin_dia = dict(base)
        sin_dia.pop("3")
        extra = dict(base, **{"7": dict(CERRADO)})
        no_bool_int = dict(base)
        no_bool_int["0"] = {"abierto": 1, "apertura": "09:30", "cierre": "23:00"}
        no_bool_str = dict(base)
        no_bool_str["0"] = {"abierto": "true", "apertura": "09:30", "cierre": "23:00"}
        for invalido in (
            sin_dia,
            extra,
            no_bool_int,
            no_bool_str,
            {"0": "abierto"},
            None,
            [],
        ):
            with self.assertRaises(ValueError):
                validar_y_normalizar_horario_semanal(invalido)

    def test_rechaza_horas_invalidas_o_rango_invertido(self):
        for apertura, cierre in (
            ("24:00", "23:00"),
            ("9:00", "23:00"),
            ("09:30:00", "23:00"),
            ("25:00", "26:00"),
            ("23:00", "09:30"),
            ("10:00", "10:00"),
            ("09:30\n", "23:00"),
            ("09:30", "23:00\n"),
        ):
            horario = _horario_valido()
            horario["0"] = {"abierto": True, "apertura": apertura, "cierre": cierre}
            with self.assertRaises(ValueError, msg=(apertura, cierre)):
                validar_y_normalizar_horario_semanal(horario)

    def test_rechaza_dia_no_dict_con_7_claves(self):
        horario = _horario_valido()
        horario["0"] = "abierto"
        with self.assertRaises(ValueError):
            validar_y_normalizar_horario_semanal(horario)


class HorarioSemanalAPITests(TestCase):
    def setUp(self):
        self.tenant = Restaurante.objects.create(nombre="Mainch Horario", slug="mainch-horario")
        self.otro = Restaurante.objects.create(nombre="Otro Horario", slug="otro-horario")
        self.url = "/r/mainch-horario/api/configuracion/horario/"
        self.url_legacy = "/api/configuracion/horario/"
        self.admin = User.objects.create_superuser("admin_horario", "h@h.cl", "x")
        PerfilAdministrador.objects.create(user=self.admin, restaurante=self.tenant)

    def _activar_sesion(self, tenant=None):
        tenant = tenant or self.tenant
        session = self.client.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        session.save()

    def test_payload_publico_none_sin_configurar(self):
        resp = self.client.get(f"/api/public/menu/?slug={self.tenant.slug}")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["horario_semanal"])

    def test_payload_publico_corrupto_degrada_a_none(self):
        Restaurante.objects.filter(pk=self.tenant.pk).update(horario_semanal={"0": "basura"})
        self.tenant.refresh_from_db()
        self.assertIsNone(obtener_horario_semanal_publico(self.tenant))
        resp = self.client.get(f"/api/public/menu/?slug={self.tenant.slug}")
        self.assertIsNone(resp.json()["horario_semanal"])

    def test_guardar_y_publicar_horario(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        horario = _horario_valido()
        with patch("Menu.views.notify_chatbot_menu_changed", return_value=True) as webhook:
            resp = self.client.post(
                self.url, data=json.dumps({"horario_semanal": horario}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["chatbot_notificado"])
        self.assertEqual(resp.json()["horario_semanal"]["6"]["cierre"], "16:15")
        webhook.assert_called_once()
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.horario_semanal["0"]["apertura"], "09:30")
        publico = self.client.get(f"/api/public/menu/?slug={self.tenant.slug}").json()
        self.assertEqual(publico["horario_semanal"]["0"]["cierre"], "23:00")

    def test_rbac_y_metodo(self):
        payload = json.dumps({"horario_semanal": _horario_valido()})
        # Anónimo con header de refuerzo -> 403.
        resp = self.client.post(
            self.url, data=payload, content_type="application/json",
            HTTP_X_ENFORCE_ADMIN="true",
        )
        self.assertEqual(resp.status_code, 403)
        # Sesión de cajero (sin staff) -> 403.
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["cajero_id"] = 99
        session.save()
        resp = self.client.post(self.url, data=payload, content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        self.client.logout()
        # Usuario autenticado no staff -> 403.
        User.objects.create_user(username="no_staff_h", password="x", is_staff=False)
        self.client.login(username="no_staff_h", password="x")
        resp = self.client.post(self.url, data=payload, content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        # Staff con GET -> 405.
        self.client.force_login(self.admin)
        self._activar_sesion()
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 405)

    def test_invalido_devuelve_400_sin_sobrescribir(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                self.url,
                data=json.dumps({"horario_semanal": {"0": {"abierto": True}}}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 400)
        webhook.assert_not_called()
        self.tenant.refresh_from_db()
        self.assertIsNone(self.tenant.horario_semanal)

    def test_aislamiento_multitenant_ignora_slug_del_body(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        resp = self.client.post(
            self.url,
            data=json.dumps({
                "horario_semanal": _horario_valido(),
                "slug": self.otro.slug,
                "restaurante_id": self.otro.id,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.otro.refresh_from_db()
        self.assertIsNone(self.otro.horario_semanal)
        self.tenant.refresh_from_db()
        self.assertIsNotNone(self.tenant.horario_semanal)

    def test_sin_sesion_en_ruta_tenant_ajena_bloquea(self):
        self.client.force_login(self.admin)
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                f"/r/{self.otro.slug}/api/configuracion/horario/",
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
            )
        self.assertIn(resp.status_code, (401, 403))
        webhook.assert_not_called()
        self.otro.refresh_from_db()
        self.tenant.refresh_from_db()
        self.assertIsNone(self.otro.horario_semanal)
        self.assertIsNone(self.tenant.horario_semanal)

    def test_sin_sesion_legacy_con_header_ajeno_devuelve_401(self):
        self.client.force_login(self.admin)
        mainch_antes = list(
            Restaurante.objects.filter(slug="mainch").values_list("slug", "horario_semanal")
        )
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                self.url_legacy,
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
                HTTP_X_TENANT_SLUG=self.otro.slug,
            )
        self.assertEqual(resp.status_code, 401)
        webhook.assert_not_called()
        self.otro.refresh_from_db()
        self.assertIsNone(self.otro.horario_semanal)
        mainch_despues = list(
            Restaurante.objects.filter(slug="mainch").values_list("slug", "horario_semanal")
        )
        self.assertEqual(mainch_antes, mainch_despues)

    def test_sesion_ajena_con_admin_de_otro_tenant_devuelve_403(self):
        self.client.force_login(self.admin)
        self._activar_sesion(self.otro)
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                f"/r/{self.otro.slug}/api/configuracion/horario/",
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 403)
        webhook.assert_not_called()
        self.otro.refresh_from_db()
        self.assertIsNone(self.otro.horario_semanal)

    def test_staff_sin_perfil_administrador_devuelve_403(self):
        staff_sin_perfil = User.objects.create_user(
            username="staff_sin_perfil", password="x", is_staff=True
        )
        self.client.force_login(staff_sin_perfil)
        self._activar_sesion()
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                self.url,
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 403)
        webhook.assert_not_called()
        self.tenant.refresh_from_db()
        self.assertIsNone(self.tenant.horario_semanal)

    def test_hora_con_salto_linea_devuelve_400(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        horario = _horario_valido()
        horario["0"] = {"abierto": True, "apertura": "09:30\n", "cierre": "23:00"}
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                self.url,
                data=json.dumps({"horario_semanal": horario}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 400)
        webhook.assert_not_called()
        self.tenant.refresh_from_db()
        self.assertIsNone(self.tenant.horario_semanal)

    def test_json_malformado_devuelve_400(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        resp = self.client.post(
            self.url, data="{no-es-json", content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_invalido_preserva_horario_guardado_y_no_notifica(self):
        horario_guardado = _horario_valido(abierto_lunes=False)
        self.tenant.horario_semanal = horario_guardado
        self.tenant.save(update_fields=["horario_semanal"])
        self.client.force_login(self.admin)
        self._activar_sesion()
        with patch("Menu.views.notify_chatbot_menu_changed") as webhook:
            resp = self.client.post(
                self.url,
                data=json.dumps({"horario_semanal": {"0": {"abierto": True}}}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 400)
        webhook.assert_not_called()
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.horario_semanal, horario_guardado)

    def test_webhook_fallido_responde_200_y_persiste(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        with patch("Menu.views.notify_chatbot_menu_changed", return_value=False):
            resp = self.client.post(
                self.url,
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["chatbot_notificado"])
        self.tenant.refresh_from_db()
        self.assertIsNotNone(self.tenant.horario_semanal)

    def test_ruta_legacy_valida_devuelve_200(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        with patch("Menu.views.notify_chatbot_menu_changed", return_value=True):
            resp = self.client.post(
                self.url_legacy,
                data=json.dumps({"horario_semanal": _horario_valido()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.tenant.refresh_from_db()
        self.assertIsNotNone(self.tenant.horario_semanal)

    def test_configuracion_general_sanitiza_tab_y_flag(self):
        self.client.force_login(self.admin)
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session.save()
        resp = self.client.get(f"/r/{self.tenant.slug}/configuracion/?tab=local")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["tab"], "local")
        self.assertFalse(resp.context["horario_semanal_configurado"])
        self.assertEqual(len(resp.context["horario_semanal_filas"]), 7)
        resp = self.client.get(f"/r/{self.tenant.slug}/configuracion/?tab=foo")
        self.assertEqual(resp.context["tab"], "dispositivo")

        self.client.post(
            self.url, data=json.dumps({"horario_semanal": _horario_valido()}),
            content_type="application/json",
        )
        resp = self.client.get(f"/r/{self.tenant.slug}/configuracion/?tab=local")
        self.assertTrue(resp.context["horario_semanal_configurado"])


class HorarioSemanalUITests(TestCase):
    def setUp(self):
        self.tenant = Restaurante.objects.create(nombre="Mainch UI", slug="mainch-ui")
        self.admin = User.objects.create_superuser("admin_ui", "a@a.cl", "x")
        PerfilAdministrador.objects.create(user=self.admin, restaurante=self.tenant)
        User.objects.create_user("cajero_ui", password="x", is_staff=False)
        self.config_url = f"/r/{self.tenant.slug}/configuracion/?tab=local"
        self.crud_url = f"/r/{self.tenant.slug}/crud/?tab=carta_publica"

    def _activar_sesion(self):
        session = self.client.session
        session["restaurante_id"] = self.tenant.id
        session["active_tenant_slug"] = self.tenant.slug
        session.save()

    def test_admin_ve_formulario_y_badge_guardado(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        html = self.client.get(self.config_url).content.decode("utf-8")
        self.assertIn('id="form-horario-semanal"', html)
        self.assertIn("Predeterminado (sin guardar)", html)
        self.assertNotIn(">Guardado<", html)
        with patch("Menu.views.notify_chatbot_menu_changed", return_value=True):
            self.client.post(f"/r/{self.tenant.slug}/api/configuracion/horario/",
                             data=json.dumps({"horario_semanal": _horario_valido()}),
                             content_type="application/json")
        html = self.client.get(self.config_url).content.decode("utf-8")
        self.assertIn("Guardado", html)
        self.assertNotIn("Predeterminado (sin guardar)", html)

    def test_cajero_ve_vista_solo_lectura_sin_formulario(self):
        self.tenant.horario_semanal = _horario_valido(abierto_lunes=False)
        self.tenant.save(update_fields=["horario_semanal"])
        self.client.login(username="cajero_ui", password="x")
        self._activar_sesion()
        html = self.client.get(self.config_url).content.decode("utf-8")
        self.assertIn("Horario Semanal", html)
        self.assertIn("Cerrado", html)
        self.assertNotIn("form-horario-semanal", html)
        self.assertNotIn("Guardar horario", html)

    def test_atajo_horario_solo_para_admin_en_carta_publica(self):
        self.client.force_login(self.admin)
        self._activar_sesion()
        html = self.client.get(self.crud_url).content.decode("utf-8")
        self.assertIn("?tab=local", html)
        self.assertIn("Horario del local", html)
        self.client.logout()
        self.client.login(username="cajero_ui", password="x")
        self._activar_sesion()
        html = self.client.get(self.crud_url).content.decode("utf-8")
        self.assertNotIn("?tab=local", html)
        self.assertNotIn("Horario del local", html)
