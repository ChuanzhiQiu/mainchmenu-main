"""
Carta Pública + Integraciones Serverless (Fase 1.2 / 1.3 — Backend).

Este módulo concentra la lógica que NO necesita request:

1. `build_public_menu_payload`: arma el JSON agrupado por sección que consume la
   carta web / chatbot, resolviendo las colaciones numeradas (3.x, 7.x, 10.x)
   como una sola tarjeta con variantes y precio vivo desde el POS.
2. `upload_image_to_supabase_storage`: sube fotos a Supabase Storage usando
   exclusivamente la librería estándar (`urllib.request`), para no engordar el
   bundle de Vercel (`maxLambdaSize: 15mb`).
3. `notify_chatbot_menu_changed`: webhook best-effort de invalidación de caché.

Reglas multi-tenant: toda lectura se filtra explícitamente por `restaurante`
(ver AGENTS.md §2) y nunca se confía en parámetros del cliente.
"""

import hashlib
import json
import logging
import os
import re
from urllib.request import Request, urlopen

from django.utils import timezone

from .models import Categoria, Menu, Plato

logger = logging.getLogger(__name__)

# Orden fijo de las grandes secciones de la carta pública.
SECCIONES_CARTA = ("Colaciones y Extras", "Platillos")

# Grupo reservado a insumos internos de POS; nunca se publica.
GRUPO_OCULTO = "Otros"

# Imagen: límite duro de 2 MB por archivo.
MAX_IMAGE_BYTES = 2 * 1024 * 1024

# Bucket por defecto en Supabase Storage.
DEFAULT_STORAGE_BUCKET = "menu-images"

# ------------------------------------------------------------------------------
# Colaciones numeradas: las 3 proteínas se agrupan en una tarjeta con variantes.
# ------------------------------------------------------------------------------
FAMILIAS_MONGOLIANA = (
    {
        "numero": "3",
        "variantes": ("3.1", "3.2", "3.3"),
        "nombre": "Colación Carne Mongoliana",
        "descripcion": (
            "Carne salteada con cebollín y zanahoria (vacuno, pollo o mixto), "
            "sin ají (ají opcional solo a pedido), c/ arroz chaufán"
        ),
        # Fila genérica archivada por 0031, fuente de la foto/descripción curada.
        "generico": "Colación Carne Mongoliana",
    },
    {
        "numero": "7",
        "variantes": ("7.1", "7.2", "7.3"),
        "nombre": "Colación Chaumín Mongoliano",
        "descripcion": (
            "Carne mongoliana con zanahoria, cebollín y fideos sazonados con soya "
            "(sin arroz)"
        ),
        "generico": "Colación Chaumín Mongoliano",
    },
    {
        "numero": "10",
        "variantes": ("10.1", "10.2", "10.3"),
        "nombre": "Colación Carne Mongoliana + Papas Fritas",
        "descripcion": (
            "Carne mongoliana con zanahoria, cebollín y sazonado con soya, más "
            "porción de papas fritas"
        ),
        "generico": "Colación Carne Mongoliana + Papas Fritas",
    },
)
_FAMILIA_POR_VARIANTE = {
    variante: familia
    for familia in FAMILIAS_MONGOLIANA
    for variante in familia["variantes"]
}


def _plato_sort_key(plato):
    """
    Ordena platos por N° de carta numérico y, en su defecto, por nombre natural.

    Espejo exacto de `Menu.views._plato_sort_key` (importar desde `views` sería
    circular: `views` importa este módulo).
    """
    code = (plato.numero_carta or "").strip()
    name_parts = [
        int(token) if token.isdigit() else token.lower()
        for token in re.split(r"(\d+)", plato.nombre or "")
    ]
    if code:
        num_parts = tuple(int(n) for n in re.findall(r"\d+", code))
        return (0, num_parts, code.lower(), name_parts)
    return (1, (), "", name_parts)


def _clave_orden(numero_carta, nombre):
    """`_plato_sort_key` para datos ya serializados (dicts, no instancias)."""
    code = (numero_carta or "").strip()
    name_parts = [
        int(token) if token.isdigit() else token.lower()
        for token in re.split(r"(\d+)", nombre or "")
    ]
    if code:
        return (0, tuple(int(n) for n in re.findall(r"\d+", code)), code.lower(), name_parts)
    return (1, (), "", name_parts)


def _serializar_plato(plato):
    """Ficha pública mínima de un plato estándar (sin variantes agrupadas)."""
    return {
        "id": plato.id,
        "numero_carta": plato.numero_carta or "",
        "nombre": plato.nombre,
        "precio": int(plato.valor),
        "categoria": plato.categoria.nombre if plato.categoria_id else "",
        "descripcion": plato.descripcion or "",
        "imagen_url": plato.imagen_url or "",
    }


def _serializar_grupo(familia, variantes, generico):
    """Tarjeta agrupada de colación: precio vivo (mínimo) y foto de la 1ª variante."""
    precio = int(min(variante.valor for variante in variantes))

    descripcion = (generico.descripcion or "").strip() if generico else ""
    if not descripcion:
        descripcion = familia["descripcion"]

    imagen_url = next(
        (v.imagen_url for v in variantes if (v.imagen_url or "").strip()), ""
    )
    if not imagen_url and generico is not None:
        imagen_url = generico.imagen_url or ""

    return {
        "id": variantes[0].id,
        "numero_carta": familia["numero"],
        "nombre": familia["nombre"],
        "precio": precio,
        "categoria": variantes[0].categoria.nombre if variantes[0].categoria_id else "",
        "descripcion": descripcion,
        "imagen_url": imagen_url or "",
        "variantes": [
            {
                "id": variante.id,
                "numero_carta": variante.numero_carta,
                "nombre": variante.nombre,
                "precio": int(variante.valor),
            }
            for variante in variantes
        ],
    }


def _platos_por_categoria(restaurante, categorias_ids, genericos):
    """
    Devuelve `{categoria_id: [ficha_plato, ...]}` con las colaciones numeradas
    colapsadas en una sola tarjeta por familia.

    Si NO hay variantes activas+visibles de una familia, la tarjeta se omite.
    """
    platos = list(
        Plato.objects.filter(
            restaurante=restaurante,
            activo=True,
            visible_en_carta=True,
            categoria_id__in=categorias_ids,
        )
        .select_related("categoria")
        .order_by("categoria_id")
    )

    por_categoria = {}
    vistos = set()
    for plato in platos:
        numero = (plato.numero_carta or "").strip()
        familia = _FAMILIA_POR_VARIANTE.get(numero)
        if familia is not None:
            # La familia se emite una sola vez, en la posición de su 1ª variante.
            if familia["numero"] in vistos:
                continue
            vistos.add(familia["numero"])
            variantes = [p for p in platos if (p.numero_carta or "").strip() in familia["variantes"]]
            por_categoria.setdefault(plato.categoria_id, []).append(
                _serializar_grupo(familia, variantes, genericos.get(familia["generico"]))
            )
            continue
        por_categoria.setdefault(plato.categoria_id, []).append(_serializar_plato(plato))

    for fichas in por_categoria.values():
        # Reordena respetando el orden natural de carta dentro de la categoría.
        fichas.sort(key=lambda ficha: _clave_orden(ficha["numero_carta"], ficha["nombre"]))
    return por_categoria


def build_public_menu_payload(restaurante) -> dict:
    """Construye el JSON completo de la carta pública de un restaurante."""
    categorias = list(
        Categoria.objects.filter(restaurante=restaurante, activo=True)
        .exclude(grupo=GRUPO_OCULTO)
        .order_by("orden", "nombre")
    )
    categorias_ids = [categoria.id for categoria in categorias]

    # Filas genéricas archivadas (0031): solo aportan descripción/foto curada.
    genericos = {
        plato.nombre: plato
        for plato in Plato.objects.filter(
            restaurante=restaurante,
            nombre__in=[familia["generico"] for familia in FAMILIAS_MONGOLIANA],
        )
    }

    platos_por_categoria = _platos_por_categoria(restaurante, categorias_ids, genericos)

    combos_por_grupo = {}
    for combo in (
        Menu.objects.filter(
            restaurante=restaurante, activo=True, visible_en_carta=True
        )
        .exclude(grupo=GRUPO_OCULTO)
        .prefetch_related("platos")
        .order_by("orden", "nombre")
    ):
        combos_por_grupo.setdefault(combo.grupo, []).append({
            "id": combo.id,
            "nombre": combo.nombre,
            "precio": int(combo.precio_menus),
            "grupo": combo.grupo,
            "platos": [plato.nombre for plato in combo.platos.all()],
            "detalle": combo.descripcion or "",
            "imagen_url": combo.imagen_url or "",
        })

    secciones = []
    for grande_categoria in SECCIONES_CARTA:
        categorias_seccion = [
            {"nombre": categoria.nombre, "grupo": grande_categoria}
            for categoria in categorias
            if categoria.grupo == grande_categoria
        ]
        platos_seccion = []
        for categoria in categorias:
            if categoria.grupo != grande_categoria:
                continue
            platos_seccion.extend(platos_por_categoria.get(categoria.id, []))

        combos_seccion = combos_por_grupo.get(grande_categoria, [])
        if not (categorias_seccion or platos_seccion or combos_seccion):
            continue

        secciones.append({
            "grande_categoria": grande_categoria,
            "categorias": categorias_seccion,
            "platos": platos_seccion,
            "combos": combos_seccion,
        })

    return {
        "restaurante": restaurante.nombre,
        "slug": restaurante.slug,
        "moneda": "CLP",
        "source": "mainchpos",
        "updated_at": timezone.now().isoformat(),
        "secciones": secciones,
    }


def _detectar_tipo_imagen(file_bytes: bytes):
    """
    Sniffing por magic bytes: nunca se confía en el Content-Type del cliente.

    Returns:
        tuple[str, str]: (extensión, mime)

    Raises:
        ValueError: si el archivo no es WebP, JPEG ni PNG.
    """
    if len(file_bytes) >= 12 and file_bytes[0:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if file_bytes[0:3] == b"\xff\xd8\xff":
        return ".jpg", "image/jpeg"
    if file_bytes[0:8] == b"\x89PNG\r\n\x1a\n":
        return ".png", "image/png"
    raise ValueError("Formato de imagen no válido. Usa WebP, JPG o PNG.")


def _slug_seguro(valor: str) -> str:
    """Slug ASCII seguro para rutas de Storage (sin traversal ni caracteres raros)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (valor or "").strip().lower()).strip("-")
    return slug or "tenant"


def upload_image_to_supabase_storage(
    file_bytes: bytes, tenant_slug: str, entity_kind: str, entity_id: int
) -> str:
    """
    Sube una imagen a Supabase Storage y devuelve su URL pública.

    Solo usa la librería estándar (urllib) para mantener el bundle de Vercel
    dentro de `maxLambdaSize: 15mb`.

    Raises:
        ValueError: archivo vacío, demasiado grande o con formato no soportado.
        RuntimeError: Supabase Storage no configurado o fallo de subida.
    """
    if not file_bytes:
        raise ValueError("El archivo de imagen está vacío.")
    if len(file_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("La imagen supera el máximo de 2 MB.")
    extension, mime = _detectar_tipo_imagen(file_bytes)

    base = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or DEFAULT_STORAGE_BUCKET).strip()
    if not base or not service_key:
        raise RuntimeError("Supabase Storage no está configurado en el servidor.")

    digest = hashlib.sha256(file_bytes).hexdigest()[:10]
    object_path = f"{_slug_seguro(tenant_slug)}/{entity_kind}-{entity_id}-{digest}{extension}"

    request = Request(
        f"{base}/storage/v1/object/{bucket}/{object_path}",
        data=file_bytes,
        method="POST",
        headers={
            "Authorization": f"Bearer {service_key}",
            "apikey": service_key,
            "Content-Type": mime,
            "x-upsert": "true",
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )
    try:
        with urlopen(request, timeout=15):
            pass
    except Exception as exc:  # urllib.error.HTTPError / URLError / timeout
        logger.warning("Fallo al subir imagen a Supabase Storage: %s", exc)
        raise RuntimeError("No se pudo subir la imagen. Intenta nuevamente.") from exc

    return f"{base}/storage/v1/object/public/{bucket}/{object_path}"


def notify_chatbot_menu_changed(restaurante) -> bool:
    """
    Webhook best-effort de invalidación de caché del chatbot.

    NUNCA lanza: un fallo del chatbot jamás debe romper un guardado en el POS.
    """
    url = (os.environ.get("CHATBOT_MENU_REFRESH_URL") or "").strip()
    if not url:
        return False

    secret = (os.environ.get("CHATBOT_MENU_SYNC_SECRET") or "").strip()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Menu-Sync-Secret"] = secret

    payload = json.dumps({"slug": restaurante.slug, "source": "mainchpos"}).encode("utf-8")
    try:
        with urlopen(Request(url, data=payload, headers=headers, method="POST"), timeout=1.5):
            pass
        return True
    except Exception as exc:
        logger.warning("No se pudo notificar al chatbot el cambio de carta: %s", exc)
        return False
