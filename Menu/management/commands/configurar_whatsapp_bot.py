"""
Menu/management/commands/configurar_whatsapp_bot.py

Provisiona o rota las credenciales de la integración WhatsApp para un tenant.

Uso:
    python manage.py configurar_whatsapp_bot --slug mi-restaurante [--activar|--desactivar] [--rotar]

Al crear la integración (o al pasar --rotar) se generan un `key_id` y un
`webhook_secret`. El comando imprime una sola vez ambos valores por stdout
para que el operador los copie a las variables de entorno de `CHATBOT_MAINCH_V1`.

Guardrail: el `webhook_secret` se guarda cifrado (Fernet). Si ya existía una
integración con credenciales y no se pasó --rotar, el secret vigente NO se
muestra (no puede recuperarse en claro sin descifrar el payload).
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from Menu.models import IntegracionWhatsApp, Restaurante


class Command(BaseCommand):
    help = (
        "Crea o actualiza la Integración WhatsApp de un restaurante y, si "
        "corresponde, genera nuevas credenciales (key_id + webhook_secret)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--slug",
            required=True,
            help="Slug del Restaurante para el cual configurar la integración.",
        )
        parser.add_argument(
            "--rotar",
            action="store_true",
            help="Rota el key_id y el webhook_secret aunque ya existan.",
        )
        parser.add_argument(
            "--activar",
            action="store_true",
            help="Marca la integración como activa.",
        )
        parser.add_argument(
            "--desactivar",
            action="store_true",
            help="Marca la integración como inactiva.",
        )

    def handle(self, *args, **options):
        slug = (options.get("slug") or "").strip()
        rotar = bool(options.get("rotar"))
        activar = bool(options.get("activar"))
        desactivar = bool(options.get("desactivar"))

        if activar and desactivar:
            raise CommandError(
                "No puedes indicar --activar y --desactivar al mismo tiempo."
            )

        try:
            restaurante = Restaurante.objects.get(slug=slug)
        except Restaurante.DoesNotExist:
            raise CommandError(
                f"Restaurante con slug '{slug}' no encontrado."
            )

        integracion = IntegracionWhatsApp.all_objects.filter(
            restaurante=restaurante
        ).first()
        creada = integracion is None
        if creada:
            integracion = IntegracionWhatsApp(restaurante=restaurante)

        if activar:
            integracion.activo = True
        elif desactivar:
            integracion.activo = False

        if creada or rotar:
            # Sin --activar explícito, respeta el estado actual (False por defecto).
            key_id, raw_secret = integracion.generar_credenciales(
                activar=integracion.activo
            )
            self.stdout.write(self.style.SUCCESS("Credenciales WhatsApp generadas."))
            self.stdout.write(f"  Restaurante : {restaurante.nombre} ({slug})")
            self.stdout.write(f"  KEY_ID={key_id}")
            self.stdout.write(f"  WEBHOOK_SECRET={raw_secret}")
            self.stdout.write(
                "  Copia estos valores en las variables de entorno de "
                "CHATBOT_MAINCH_V1 (no se volverán a mostrar)."
            )
        else:
            # Sin --rotar: conserva credenciales vigentes y solo sincroniza `activo`.
            IntegracionWhatsApp.all_objects.filter(pk=integracion.pk).update(
                activo=integracion.activo, actualizado_en=timezone.now()
            )
            integracion.refresh_from_db()
            self.stdout.write(
                self.style.WARNING(
                    "Integración existente actualizada sin rotar credenciales "
                    "(usa --rotar para generar un nuevo par)."
                )
            )
            self.stdout.write(f"  Restaurante : {restaurante.nombre} ({slug})")
            self.stdout.write(f"  KEY_ID={integracion.key_id}")
            self.stdout.write(f"  ACTIVO={integracion.activo}")
