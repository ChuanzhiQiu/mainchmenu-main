"""
Menu/management/commands/sanitizar_entorno_pruebas.py

Sanitiza un entorno de PRUEBAS (staging/local) para que las credenciales reales
de producción nunca viajen en una copia de la base de datos:

- Limpia `credenciales_cifradas` y desactiva `IntegracionUberEats`.
- Limpia `credenciales_cifradas`, desactiva y rota `key_id` de
  `IntegracionWhatsApp`.
- Limpia `credenciales_cifradas` y desactiva `permite_delivery` en
  `ConfiguracionRestaurante` (API keys de PedidosYa / Rappi / webhooks).
- Rota `Restaurante.api_key_delivery` a una clave aleatoria nueva por tenant.

Guardrails:
- BLOQUEADO si `APP_ENV == 'production'` (ni siquiera permite `--dry-run`).
- Exige `--dry-run` (inspección) o `--confirm` (mutación real).
- Opera sobre TODOS los tenants (`all_objects` / manager sin scope de tenant),
  porque en CLI no hay contexto de tenant activo.
"""
from __future__ import annotations

import secrets
import uuid
from typing import Dict

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from Menu.models import (
    ConfiguracionRestaurante,
    IntegracionUberEats,
    IntegracionWhatsApp,
    Restaurante,
)


class Command(BaseCommand):
    help = (
        "Sanitiza un entorno de pruebas: borra credenciales cifradas, desactiva "
        "integraciones y rota las API keys de delivery de cada restaurante."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Muestra cuántos registros serían sanitizados sin modificar la BD.",
        )
        parser.add_argument(
            "--confirm",
            action="store_true",
            help="Ejecuta la sanitización real dentro de una transacción.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        confirm = bool(options.get("confirm"))

        # Lock de seguridad: nunca contra producción, ni siquiera en dry-run.
        if getattr(settings, "APP_ENV", "local") == "production":
            raise CommandError(
                "Bloqueado: sanitizar_entorno_pruebas no puede ejecutarse cuando "
                "APP_ENV=production."
            )

        if not dry_run and not confirm:
            raise CommandError(
                "Debes indicar --dry-run para inspeccionar o --confirm para "
                "sanitizar el entorno de pruebas."
            )

        counts = self._counts()

        if dry_run:
            self.stdout.write(self.style.WARNING("MODO DRY-RUN: no se modificó la BD."))
            self._report(counts, verb="serían sanitizados")
            return

        with transaction.atomic():
            self._sanitize()

        self.stdout.write(self.style.SUCCESS("Entorno de pruebas sanitizado."))
        self._report(counts, verb="sanitizados")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _counts(self) -> Dict[str, int]:
        return {
            "restaurantes": Restaurante.objects.count(),
            "integraciones_uber": IntegracionUberEats.all_objects.count(),
            "integraciones_whatsapp": IntegracionWhatsApp.all_objects.count(),
            "configuraciones": ConfiguracionRestaurante.all_objects.count(),
        }

    def _sanitize(self) -> None:
        IntegracionUberEats.all_objects.update(
            credenciales_cifradas="",
            activa=False,
            ultimo_error="",
        )
        IntegracionWhatsApp.all_objects.update(
            credenciales_cifradas="",
            activo=False,
        )
        for integracion in IntegracionWhatsApp.all_objects.only("id"):
            integracion.key_id = f"wa_{secrets.token_hex(16)}"
            integracion.save(update_fields=["key_id"])

        ConfiguracionRestaurante.all_objects.update(
            credenciales_cifradas="",
            permite_delivery=False,
        )

        for restaurante in Restaurante.objects.only("id", "api_key_delivery"):
            restaurante.api_key_delivery = uuid.uuid4().hex
            restaurante.save(update_fields=["api_key_delivery"])

    def _report(self, counts: Dict[str, int], verb: str) -> None:
        for label, key in (
            ("Restaurantes (API keys rotadas)", "restaurantes"),
            ("Integraciones Uber Eats", "integraciones_uber"),
            ("Integraciones WhatsApp (key_id rotado)", "integraciones_whatsapp"),
            ("Configuraciones de restaurante", "configuraciones"),
        ):
            self.stdout.write(f"  - {label}: {counts[key]} {verb}")
