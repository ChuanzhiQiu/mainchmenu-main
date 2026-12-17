"""
Tests de aislamiento de entornos: carga de .env, resolución de APP_ENV,
guardrails de SSL/PostgreSQL, header X-Robots-Tag, banner de entorno y
comando de sanitización de la BD de pruebas.
"""
from __future__ import annotations

import uuid
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from MainchApp.env_config import (
    load_dotenv_file,
    parse_bool,
    resolve_app_env,
    should_require_db_ssl,
    should_require_postgres,
)
from Menu.context_processors import app_environment
from Menu.models import (
    ConfiguracionRestaurante,
    IntegracionUberEats,
    IntegracionWhatsApp,
    Plato,
    Restaurante,
)


class ParseBoolTests(TestCase):
    def test_empty_and_none_return_default(self):
        self.assertTrue(parse_bool(None, default=True))
        self.assertFalse(parse_bool(None, default=False))
        self.assertTrue(parse_bool("   ", default=True))
        self.assertFalse(parse_bool("", default=False))

    def test_truthy_and_falsy_values(self):
        for value in ("1", "true", "TRUE", "t", "yes", "on", " True "):
            self.assertTrue(parse_bool(value), msg=value)
        for value in ("0", "false", "FALSE", "f", "no", "off", " Off "):
            self.assertFalse(parse_bool(value), msg=value)

    def test_unknown_value_falls_back_to_default(self):
        self.assertTrue(parse_bool("maybe", default=True))
        self.assertFalse(parse_bool("maybe", default=False))


class LoadDotenvFileTests(TestCase):
    def _write_env(self, tmpdir: str, content: str) -> Path:
        path = Path(tmpdir) / ".env"
        path.write_text(content, encoding="utf-8")
        return path

    def test_loads_keys_strips_quotes_and_export_prefix(self):
        with TemporaryDirectory() as tmp:
            path = self._write_env(
                tmp,
                "\n".join(
                    [
                        "# comentario",
                        "",
                        "SECRET_KEY='abc123'",
                        'DEBUG="True"',
                        "export APP_ENV = staging ",
                        "EMPTY=",
                        "SIN_IGUAL",
                    ]
                ),
            )
            environ: dict = {}
            loaded = load_dotenv_file(path, environ)

        self.assertEqual(loaded, 4)
        self.assertEqual(environ["SECRET_KEY"], "abc123")
        self.assertEqual(environ["DEBUG"], "True")
        self.assertEqual(environ["APP_ENV"], "staging")
        self.assertEqual(environ["EMPTY"], "")

    def test_does_not_overwrite_existing_env_vars(self):
        with TemporaryDirectory() as tmp:
            path = self._write_env(tmp, "APP_ENV=local\nNUEVO=valor\n")
            environ = {"APP_ENV": "production"}
            loaded = load_dotenv_file(path, environ)

        self.assertEqual(loaded, 1)
        self.assertEqual(environ["APP_ENV"], "production")
        self.assertEqual(environ["NUEVO"], "valor")

    def test_skips_when_vercel_is_set(self):
        with TemporaryDirectory() as tmp:
            path = self._write_env(tmp, "APP_ENV=local\n")
            environ: dict = {"VERCEL": "1"}
            loaded = load_dotenv_file(path, environ)

        self.assertEqual(loaded, 0)
        self.assertNotIn("APP_ENV", environ)

    def test_skips_when_skip_dotenv_is_set(self):
        with TemporaryDirectory() as tmp:
            path = self._write_env(tmp, "APP_ENV=local\n")
            environ: dict = {"SKIP_DOTENV": "1"}
            loaded = load_dotenv_file(path, environ)

        self.assertEqual(loaded, 0)
        self.assertNotIn("APP_ENV", environ)

    def test_missing_file_returns_zero(self):
        with TemporaryDirectory() as tmp:
            environ: dict = {}
            loaded = load_dotenv_file(Path(tmp) / "no-existe.env", environ)

        self.assertEqual(loaded, 0)


class ResolveAppEnvTests(TestCase):
    def test_explicit_app_env_and_aliases(self):
        self.assertEqual(resolve_app_env({"APP_ENV": "prod"}), "production")
        self.assertEqual(resolve_app_env({"APP_ENV": "preview"}), "staging")
        self.assertEqual(resolve_app_env({"APP_ENV": "dev"}), "local")
        self.assertEqual(resolve_app_env({"APP_ENV": "development"}), "local")
        self.assertEqual(resolve_app_env({"APP_ENV": " Test "}), "test")
        self.assertEqual(resolve_app_env({"APP_ENV": "production"}), "production")

    def test_falls_back_to_vercel_env(self):
        self.assertEqual(resolve_app_env({"VERCEL_ENV": "production"}), "production")
        self.assertEqual(resolve_app_env({"VERCEL_ENV": "preview"}), "staging")
        self.assertEqual(resolve_app_env({"VERCEL_ENV": "development"}), "local")

    def test_defaults_to_local(self):
        self.assertEqual(resolve_app_env({}), "local")

    def test_explicit_app_env_wins_over_vercel_env(self):
        self.assertEqual(
            resolve_app_env({"APP_ENV": "staging", "VERCEL_ENV": "production"}),
            "staging",
        )


class ShouldRequireDbSslTests(TestCase):
    def test_explicit_override_wins(self):
        self.assertTrue(
            should_require_db_ssl("postgres://u:p@localhost:5432/db", {"DB_SSL_REQUIRE": "1"})
        )
        self.assertFalse(
            should_require_db_ssl(
                "postgres://u:p@db.remote.io:5432/db", {"DB_SSL_REQUIRE": "0"}
            )
        )

    def test_sqlite_never_requires_ssl(self):
        self.assertFalse(should_require_db_ssl("sqlite:///db.sqlite3", {}))

    def test_local_hosts_do_not_require_ssl(self):
        for host in (
            "localhost",
            "127.0.0.1",
            "db",
            "postgres",
            "host.docker.internal",
        ):
            url = f"postgres://user:pass@{host}:5432/mainch"
            self.assertFalse(should_require_db_ssl(url, {}), msg=url)

    def test_remote_supabase_requires_ssl(self):
        url = "postgresql://user:pass@db.xxxxx.supabase.co:5432/postgres"
        self.assertTrue(should_require_db_ssl(url, {}))


class ShouldRequirePostgresTests(TestCase):
    def test_explicit_override_wins(self):
        self.assertTrue(should_require_postgres({"REQUIRE_POSTGRES": "1"}))
        self.assertFalse(should_require_postgres({"REQUIRE_POSTGRES": "0", "VERCEL": "1"}))

    def test_vercel_requires_postgres(self):
        self.assertTrue(should_require_postgres({"VERCEL": "1"}))

    def test_default_local_is_false(self):
        self.assertFalse(should_require_postgres({}))


class RobotsHeaderTests(TestCase):
    def test_noindex_header_on_staging_and_local(self):
        for env in ("staging", "local"):
            with override_settings(APP_ENV=env):
                response = self.client.get("/login/")
            self.assertEqual(
                response.get("X-Robots-Tag"), "noindex, nofollow", msg=f"APP_ENV={env}"
            )

    def test_no_header_in_production(self):
        with override_settings(APP_ENV="production"):
            response = self.client.get("/login/")
        self.assertIsNone(response.get("X-Robots-Tag"))

    def test_noindex_header_on_404_route_in_staging(self):
        with override_settings(APP_ENV="staging"):
            response = self.client.get("/r/restaurante-inexistente-xyz/kds/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get("X-Robots-Tag"), "noindex, nofollow")

    def test_noindex_header_on_cross_tenant_forbidden_in_staging(self):
        tenant_a = Restaurante.objects.create(nombre="Tenant Robots A", slug="robots-a")
        Restaurante.objects.create(nombre="Tenant Robots B", slug="robots-b")
        session = self.client.session
        session["restaurante_id"] = tenant_a.id
        session.save()

        with override_settings(APP_ENV="staging"):
            response = self.client.get("/r/robots-b/kds/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get("X-Robots-Tag"), "noindex, nofollow")


class AppEnvironmentContextProcessorTests(TestCase):
    def test_context_values(self):
        with override_settings(APP_ENV="staging"):
            ctx = app_environment(None)
        self.assertEqual(ctx["app_env"], "staging")
        self.assertTrue(ctx["is_non_production"])
        self.assertEqual(ctx["app_env_label"], "STAGING")
        self.assertIn(ctx["db_engine_label"], ("PostgreSQL", "SQLite"))

    def test_context_values_local(self):
        with override_settings(APP_ENV="local"):
            ctx = app_environment(None)
        self.assertEqual(ctx["app_env_label"], "LOCAL")
        self.assertTrue(ctx["is_non_production"])

    def test_production_is_not_non_production(self):
        with override_settings(APP_ENV="production"):
            ctx = app_environment(None)
        self.assertFalse(ctx["is_non_production"])
        self.assertEqual(ctx["app_env_label"], "PRODUCTION")


class EnvBannerTemplateTests(TestCase):
    def test_banner_rendered_when_non_production(self):
        with override_settings(APP_ENV="staging"):
            response = self.client.get("/login/")
        self.assertContains(response, 'data-env-banner="staging"')
        self.assertContains(response, "print:hidden")

    def test_banner_absent_when_production(self):
        with override_settings(APP_ENV="production"):
            response = self.client.get("/login/")
        self.assertNotContains(response, 'data-env-banner=')

    def test_banner_hidden_when_printing(self):
        with override_settings(APP_ENV="staging"):
            response = self.client.get("/login/")
        self.assertContains(response, "@media print")
        self.assertContains(response, "[data-env-banner]")
        self.assertContains(response, "display: none !important;")


class SanitizarEntornoPruebasCommandTests(TestCase):
    def setUp(self):
        self.restaurante_a = Restaurante.objects.create(
            nombre="Tenant A", slug="tenant-a"
        )
        self.restaurante_b = Restaurante.objects.create(
            nombre="Tenant B", slug="tenant-b"
        )
        self.api_key_a = str(self.restaurante_a.api_key_delivery)
        self.api_key_b = str(self.restaurante_b.api_key_delivery)

        self.uber_a = IntegracionUberEats.all_objects.create(
            restaurante=self.restaurante_a,
            credenciales_cifradas="payload-cifrado-a",
            activa=True,
        )
        self.uber_b = IntegracionUberEats.all_objects.create(
            restaurante=self.restaurante_b,
            credenciales_cifradas="payload-cifrado-b",
            activa=True,
        )
        self.config_a = ConfiguracionRestaurante.all_objects.create(
            restaurante=self.restaurante_a,
            credenciales_cifradas="payload-config-a",
        )
        self.config_b = ConfiguracionRestaurante.all_objects.create(
            restaurante=self.restaurante_b,
            credenciales_cifradas="payload-config-b",
        )
        self.wa_a = IntegracionWhatsApp.all_objects.create(
            restaurante=self.restaurante_a,
            activo=True,
        )
        self.wa_a.set_webhook_secret("secret-wa-a")
        self.wa_a.save()
        self.wa_b = IntegracionWhatsApp.all_objects.create(
            restaurante=self.restaurante_b,
            activo=True,
        )
        self.wa_b.set_webhook_secret("secret-wa-b")
        self.wa_b.save()
        self.wa_key_a = self.wa_a.key_id
        self.wa_key_b = self.wa_b.key_id
        self.plato_a = Plato.all_objects.create(
            nombre="Plato Sanitizado A",
            valor="1000.00",
            restaurante=self.restaurante_a,
        )

    def _call(self, *args):
        out = StringIO()
        call_command("sanitizar_entorno_pruebas", *args, stdout=out)
        return out.getvalue()

    def test_blocked_in_production_and_leaves_db_untouched(self):
        with override_settings(APP_ENV="production"):
            with self.assertRaises(CommandError):
                self._call("--confirm")

        self.uber_a.refresh_from_db()
        self.restaurante_a.refresh_from_db()
        self.assertEqual(self.uber_a.credenciales_cifradas, "payload-cifrado-a")
        self.assertTrue(self.uber_a.activa)
        self.assertEqual(self.restaurante_a.api_key_delivery, self.api_key_a)

    def test_dry_run_also_blocked_in_production(self):
        with override_settings(APP_ENV="production"):
            with self.assertRaises(CommandError):
                self._call("--dry-run")

    def test_requires_confirm_or_dry_run(self):
        with override_settings(APP_ENV="staging"):
            with self.assertRaises(CommandError):
                self._call()

    def test_dry_run_reports_without_modifying_db(self):
        with override_settings(APP_ENV="staging"):
            output = self._call("--dry-run")

        self.assertIn("DRY-RUN", output)
        self.uber_a.refresh_from_db()
        self.config_a.refresh_from_db()
        self.restaurante_a.refresh_from_db()
        self.assertEqual(self.uber_a.credenciales_cifradas, "payload-cifrado-a")
        self.assertTrue(self.uber_a.activa)
        self.assertEqual(self.config_a.credenciales_cifradas, "payload-config-a")
        self.assertEqual(self.restaurante_a.api_key_delivery, self.api_key_a)

    def test_confirm_sanitizes_all_tenants(self):
        with override_settings(APP_ENV="staging"):
            output = self._call("--confirm")

        self.assertIn("sanitizado", output.lower())

        for uber in (self.uber_a, self.uber_b):
            uber.refresh_from_db()
            self.assertEqual(uber.credenciales_cifradas, "")
            self.assertFalse(uber.activa)

        for config in (self.config_a, self.config_b):
            config.refresh_from_db()
            self.assertEqual(config.credenciales_cifradas, "")
            self.assertFalse(config.permite_delivery)

        self.restaurante_a.refresh_from_db()
        self.restaurante_b.refresh_from_db()
        self.assertNotEqual(self.restaurante_a.api_key_delivery, self.api_key_a)
        self.assertNotEqual(self.restaurante_b.api_key_delivery, self.api_key_b)
        self.assertNotEqual(
            self.restaurante_a.api_key_delivery, self.restaurante_b.api_key_delivery
        )
        # Rotated keys are valid uuid4 hex strings within max_length=100
        for key in (
            self.restaurante_a.api_key_delivery,
            self.restaurante_b.api_key_delivery,
        ):
            uuid.UUID(str(key))
            self.assertLessEqual(len(key), 100)

    def test_confirm_rota_credenciales_whatsapp_y_conserva_platos(self):
        with override_settings(APP_ENV="staging"):
            self._call("--confirm")

        for integracion, key_original in (
            (self.wa_a, self.wa_key_a),
            (self.wa_b, self.wa_key_b),
        ):
            integracion.refresh_from_db()
            self.assertEqual(integracion.credenciales_cifradas, "")
            self.assertFalse(integracion.activo)
            self.assertNotEqual(integracion.key_id, key_original)
            self.assertTrue(integracion.key_id.startswith("wa_"))
            self.assertEqual(integracion.get_webhook_secret(), "")

        self.assertTrue(Plato.all_objects.filter(pk=self.plato_a.pk).exists())
        self.assertTrue(
            Restaurante.objects.filter(pk=self.restaurante_a.pk).exists()
        )
        self.assertTrue(
            Restaurante.objects.filter(pk=self.restaurante_b.pk).exists()
        )
