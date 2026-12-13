"""
Schema migration: interruptor de "Agotado hoy" para platos y combos.

Contexto
--------
Durante el servicio (peak de almuerzo) el plato se agota y el cajero necesita un
gesto de 1 toque. Antes la única salida era ocultar el plato de la carta
(`visible_en_carta=False`), lo que además de esconderlo hacía que el bot dijera
"no manejamos eso" en vez de "hoy está agotado".

`agotado` desacopla ambas cosas: el item sigue publicado en la carta pública con
su precio e imagen, pero marcado como agotado hoy, y el bot bloquea el pedido
con un mensaje correcto.

Reglas
------
- Es un booleano puro por tenant (`default=False`), sin `db_index`: el filtro
  real sigue siendo `activo`/`visible_en_carta` y el flag se evalúa al serializar.
- `visible_en_carta` y `Plato.nombre` NO se tocan: el aislamiento y la etiqueta
  del POS quedan intactos (AGENTS.md §2 y §3).
- Idempotente por ser una migración de esquema de Django.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('Menu', '0039_backfill_nombre_publico_y_descripciones'),
    ]

    operations = [
        migrations.AddField(
            model_name='plato',
            name='agotado',
            field=models.BooleanField(
                default=False,
                verbose_name='Agotado hoy',
                help_text=(
                    'Si es True, el plato sigue visible en la carta pública marcado '
                    'como agotado hoy y el bot bloquea pedidos sin decir que no se maneja.'
                ),
            ),
        ),
        migrations.AddField(
            model_name='menu',
            name='agotado',
            field=models.BooleanField(
                default=False,
                verbose_name='Agotado hoy',
                help_text=(
                    'Si es True, el menú/combo aparece como agotado hoy en la carta '
                    'pública y el bot bloquea pedidos.'
                ),
            ),
        ),
    ]
