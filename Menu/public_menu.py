"""
Carta Pública + Integraciones Serverless (Fase 1.2 / 1.3 — Backend).

Este módulo concentra la lógica que NO necesita request:

1. `build_public_menu_payload`: arma el JSON por sección que consume la carta web
   / chatbot. Cada plato activo y visible se publica 1:1 (incluidas las
   colaciones numeradas 3.x, 7.x, 10.x), con su propio precio, foto y número.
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

# Sección de destino de cada grupo de `Categoria`. `"Otros"` es un cajón de
# sastre interno, pero si el restaurante marca un plato como visible debe
# publicarse igual: se reasigna a "Colaciones y Extras" (nunca se descarta).
SECCION_POR_GRUPO = {
    "Colaciones y Extras": "Colaciones y Extras",
    "Platillos": "Platillos",
    "Otros": "Colaciones y Extras",
}

# Descripción por defecto que escribía la migración legacy del POS. Es
# boilerplate interno: jamás debe llegar al cliente.
DESCRIPCION_PLACEHOLDER_LEGACY = "Migrado desde base legacy."

# Imagen: límite duro de 2 MB por archivo.
MAX_IMAGE_BYTES = 2 * 1024 * 1024

# Bucket por defecto en Supabase Storage.
DEFAULT_STORAGE_BUCKET = "menu-images"

# Horario semanal configurable: claves "0" (lunes) a "6" (domingo).
DIAS_SEMANA_HORARIO = (
    ("0", "Lunes"),
    ("1", "Martes"),
    ("2", "Miércoles"),
    ("3", "Jueves"),
    ("4", "Viernes"),
    ("5", "Sábado"),
    ("6", "Domingo"),
)

# Borrador UI por defecto: NUNCA se guarda solo si `horario_semanal` es None.
DEFAULT_HORARIO_SEMANAL = {
    "0": {"abierto": True, "apertura": "09:30", "cierre": "23:00"},
    "1": {"abierto": True, "apertura": "09:30", "cierre": "23:00"},
    "2": {"abierto": True, "apertura": "09:30", "cierre": "23:00"},
    "3": {"abierto": True, "apertura": "09:30", "cierre": "23:00"},
    "4": {"abierto": True, "apertura": "11:00", "cierre": "23:45"},
    "5": {"abierto": True, "apertura": "11:00", "cierre": "23:45"},
    "6": {"abierto": True, "apertura": "12:00", "cierre": "16:15"},
}

_HORA_24H_RE = re.compile(r"\A(?:[01]\d|2[0-3]):[0-5]\d\Z")
_CLAVES_HORARIO = {clave for clave, _label in DIAS_SEMANA_HORARIO}


def validar_y_normalizar_horario_semanal(raw) -> dict:
    """
    Valida y normaliza el horario semanal a exactamente 7 claves "0".."6".

    Día abierto: `apertura`/`cierre` estrictos HH:MM (24h) con `apertura < cierre`.
    Día cerrado: `apertura` y `cierre` se normalizan a None.

    Raises:
        ValueError: ante estructura, tipos, horas o rangos inválidos.
    """
    if not isinstance(raw, dict):
        raise ValueError("El horario semanal debe ser un objeto con los 7 días.")
    claves = set(raw.keys())
    if claves != _CLAVES_HORARIO:
        raise ValueError("El horario semanal debe contener exactamente los días \"0\" a \"6\".")

    normalizado = {}
    for clave, label in DIAS_SEMANA_HORARIO:
        entrada = raw[clave]
        if not isinstance(entrada, dict):
            raise ValueError(f"El día {label} debe ser un objeto.")
        abierto = entrada.get("abierto")
        if not isinstance(abierto, bool):
            raise ValueError(f"El campo 'abierto' de {label} debe ser booleano.")
        if not abierto:
            normalizado[clave] = {"abierto": False, "apertura": None, "cierre": None}
            continue
        apertura = entrada.get("apertura")
        cierre = entrada.get("cierre")
        if not isinstance(apertura, str) or not _HORA_24H_RE.fullmatch(apertura):
            raise ValueError(f"La hora de apertura de {label} debe tener formato HH:MM (00:00-23:59).")
        if not isinstance(cierre, str) or not _HORA_24H_RE.fullmatch(cierre):
            raise ValueError(f"La hora de cierre de {label} debe tener formato HH:MM (00:00-23:59).")
        if cierre <= apertura:
            raise ValueError(f"En {label} la hora de cierre debe ser posterior a la de apertura.")
        normalizado[clave] = {"abierto": True, "apertura": apertura, "cierre": cierre}
    return normalizado


def obtener_horario_semanal_publico(restaurante):
    """Horario semanal normalizado del restaurante o None si no está configurado."""
    if restaurante is None or getattr(restaurante, "horario_semanal", None) is None:
        return None
    try:
        return validar_y_normalizar_horario_semanal(restaurante.horario_semanal)
    except ValueError as exc:
        logger.warning("Horario semanal inválido en restaurante %s: %s", restaurante.pk, exc)
        return None


def construir_filas_horario_semanal(restaurante):
    """Filas para la UI de configuración: (filas, configurado)."""
    horario = obtener_horario_semanal_publico(restaurante)
    configurado = horario is not None
    source = horario if configurado else DEFAULT_HORARIO_SEMANAL
    filas = []
    for clave, label in DIAS_SEMANA_HORARIO:
        entrada = source[clave]
        filas.append({
            "key": clave,
            "label": label,
            "abierto": bool(entrada["abierto"]),
            "apertura": entrada["apertura"] or "",
            "cierre": entrada["cierre"] or "",
            "default_apertura": DEFAULT_HORARIO_SEMANAL[clave]["apertura"],
            "default_cierre": DEFAULT_HORARIO_SEMANAL[clave]["cierre"],
        })
    return filas, configurado


def _clave_orden(numero_carta, nombre):
    """
    Clave de orden por N° de carta numérico y, en su defecto, por nombre natural.

    Espejo exacto de `_plato_sort_key` para datos ya serializados (dicts).
    """
    code = (numero_carta or "").strip()
    name_parts = [
        int(token) if token.isdigit() else token.lower()
        for token in re.split(r"(\d+)", nombre or "")
    ]
    if code:
        return (0, tuple(int(n) for n in re.findall(r"\d+", code)), code.lower(), name_parts)
    return (1, (), "", name_parts)


def _plato_sort_key(plato):
    """Ordena platos por N° de carta numérico y, en su defecto, por nombre natural.

    El nombre de desempate es el público (`nombre_publico` con fallback a
    `nombre`), para que la carta no quede ordenada por la etiqueta cruda del POS.
    Espejo exacto de `Menu.views._plato_sort_key` (importar desde `views` sería
    circular: `views` importa este módulo).
    """
    return _clave_orden(plato.numero_carta, _nombre_publico(plato))


def _nombre_publico(plato):
    """Nombre de cara al cliente: `nombre_publico` y, si está vacío, `nombre`."""
    return (plato.nombre_publico or plato.nombre or "").strip()


def _serializar_plato(plato):
    """Ficha pública de un plato: siempre 1:1, sin agrupaciones."""
    return {
        "id": plato.id,
        "numero_carta": plato.numero_carta or "",
        "nombre": _nombre_publico(plato),
        "nombre_pos": (plato.nombre or "").strip(),
        "precio": int(plato.valor),
        "categoria": plato.categoria.nombre if plato.categoria_id else "",
        "descripcion": _descripcion_publica(plato.descripcion),
        "imagen_url": plato.imagen_url or "",
        "agotado": bool(plato.agotado),
    }


def _descripcion_publica(descripcion):
    """Normaliza la descripción de cara al cliente (defensa ante datos sucios)."""
    texto = (descripcion or "").strip()
    if texto == DESCRIPCION_PLACEHOLDER_LEGACY:
        return ""
    return texto


def _platos_por_categoria(restaurante, categorias_ids):
    """
    Devuelve `{categoria_id: [ficha_plato, ...]}` con TODOS los platos activos y
    visibles de la carta, cada uno con su propia ficha (sin agrupar variantes).

    Los platos archivados (`activo=False`) quedan excluidos por el filtro.
    Un plato `agotado=True` con `visible_en_carta=True` SÍ se publica: el
    indicador viaja en la ficha para que la carta y el bot lo muestren agotado
    hoy sin decir que no se maneja.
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
    for plato in platos:
        por_categoria.setdefault(plato.categoria_id, []).append(_serializar_plato(plato))

    for platos_categoria in por_categoria.values():
        platos_categoria.sort(
            key=lambda ficha: _clave_orden(ficha["numero_carta"], ficha["nombre"])
        )
    return por_categoria


def build_public_menu_payload(restaurante) -> dict:
    """
    Construye el JSON completo de la carta pública de un restaurante.

    Toda categoría activa participa: el `grupo` solo decide a qué sección va
    (`"Otros"` cae en "Colaciones y Extras"). Un plato marcado como
    `visible_en_carta=True` nunca se descarta en silencio (AGENTS.md §3).
    """
    categorias = list(
        Categoria.objects.filter(restaurante=restaurante, activo=True).order_by(
            "orden", "nombre"
        )
    )
    categorias_ids = [categoria.id for categoria in categorias]

    platos_por_categoria = _platos_por_categoria(restaurante, categorias_ids)

    combos_por_grupo = {}
    for combo in (
        Menu.objects.filter(restaurante=restaurante, activo=True, visible_en_carta=True)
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
            "agotado": bool(combo.agotado),
        })

    secciones = []
    for grande_categoria in SECCIONES_CARTA:
        categorias_de_la_seccion = [
            categoria
            for categoria in categorias
            if SECCION_POR_GRUPO.get(categoria.grupo, "Colaciones y Extras")
            == grande_categoria
        ]
        categorias_seccion = [
            {"nombre": categoria.nombre, "grupo": grande_categoria}
            for categoria in categorias_de_la_seccion
        ]
        platos_seccion = []
        for categoria in categorias_de_la_seccion:
            platos_seccion.extend(platos_por_categoria.get(categoria.id, []))

        combos_seccion = [
            combo
            for grupo, combos in combos_por_grupo.items()
            if SECCION_POR_GRUPO.get(grupo, "Colaciones y Extras") == grande_categoria
            for combo in combos
        ]
        combos_seccion.sort(key=lambda combo: (combo["nombre"], combo["id"]))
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
        "horario_semanal": obtener_horario_semanal_publico(restaurante),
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
