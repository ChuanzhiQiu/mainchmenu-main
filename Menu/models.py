from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import secrets
import uuid
from django.db import models
from django.core.exceptions import ValidationError, ObjectDoesNotExist
from django.utils import timezone
from django.utils.text import slugify
from django.contrib.auth.models import User
from django.contrib.auth.hashers import make_password, check_password
from Menu.managers import TenantManager


# ==============================================================================
# PROMOCIONES POR CANAL DE VENTA (constantes compartidas Plato / Menu)
# ==============================================================================
PROMO_NINGUNA = 'NINGUNA'
PROMO_2X1 = '2X1'
PROMO_DESCUENTO_PCT = 'DESCUENTO_PCT'
PROMO_PRECIO_FIJO = 'PRECIO_PROMO'
PROMO_CHOICES = [
    (PROMO_NINGUNA, 'Sin promoción'),
    (PROMO_2X1, '2x1'),
    (PROMO_DESCUENTO_PCT, 'Descuento %'),
    (PROMO_PRECIO_FIJO, 'Precio promocional'),
]


# ==============================================================================
# SECCIONES DE LA CARTA PÚBLICA (agrupación de cara al cliente)
# ==============================================================================
GRUPO_CARTA_CHOICES = [
    ("Colaciones y Extras", "Colaciones y Extras"),
    ("Platillos", "Platillos"),
    ("Otros", "Otros"),
]


def _validar_promocion_canal(precio, tipo_promocion, valor_promocion):
    """
    Normaliza y valida la promoción de un price tier de canal.

    Devuelve el `valor_promocion` normalizado (``None`` para NINGUNA y 2X1) o
    lanza ``ValidationError`` si la combinación tipo/valor es inconsistente.
    Trabaja exclusivamente con ``Decimal`` (nunca ``float``).
    """
    tipo = tipo_promocion or PROMO_NINGUNA
    tipos_validos = [choice[0] for choice in PROMO_CHOICES]
    if tipo not in tipos_validos:
        raise ValidationError(f"Tipo de promoción inválido: '{tipo}'.")

    if tipo in (PROMO_NINGUNA, PROMO_2X1):
        return None

    if valor_promocion is None or valor_promocion == '':
        raise ValidationError(
            f"La promoción '{tipo}' requiere un valor de promoción."
        )

    try:
        valor = Decimal(str(valor_promocion))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("El valor de promoción debe ser un número decimal válido.")

    if tipo == PROMO_DESCUENTO_PCT:
        if valor <= 0 or valor > 100:
            raise ValidationError(
                "El descuento porcentual debe ser mayor que 0 y menor o igual a 100."
            )
        return valor

    # PROMO_PRECIO_FIJO
    if valor < 0:
        raise ValidationError("El precio promocional no puede ser negativo.")
    if precio is None or valor >= Decimal(str(precio)):
        raise ValidationError(
            "El precio promocional debe ser estrictamente menor que el precio del canal."
        )
    return valor



# ==============================================================================
# MULTI-RESTAURANTE / MULTI-TENANCY (MAINCH COMO CLIENTE BASE)
# ==============================================================================

class Restaurante(models.Model):
    """
    Representa a cada restaurante cliente dentro del sistema multi-inquilino.
    Por defecto, el inquilino principal y único inicial es 'Mainch'.
    """
    nombre = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)
    direccion = models.CharField(max_length=255, blank=True, default="Valparaíso, Chile")
    telefono = models.CharField(max_length=50, blank=True, default="+56 9 1234 5678")
    activo = models.BooleanField(default=True, db_index=True)
    api_key_delivery = models.CharField(
        max_length=100,
        unique=True,
        default=uuid.uuid4,
        verbose_name="API Key Delivery (Webhooks)"
    )
    creado_el = models.DateTimeField(auto_now_add=True)

    # ------------------------------------------------------------------
    # Flags de módulos opcionales por restaurante (control del desarrollador).
    # Permiten desactivar verticales completas sin afectar al resto del POS.
    # ------------------------------------------------------------------
    modulo_inventario = models.BooleanField(
        default=True,
        verbose_name='Módulo Inventario, Recetas e IA'
    )
    modulo_salones_mesas = models.BooleanField(
        default=True,
        verbose_name='Módulo Salones y Mesas'
    )
    modulo_delivery = models.BooleanField(
        default=True,
        verbose_name='Módulo Delivery, Webhooks y Precios por Canal'
    )
    modulo_cajeros = models.BooleanField(
        default=True,
        verbose_name='Módulo Cajeros, PIN y Turnos'
    )
    horario_semanal = models.JSONField(
        null=True,
        blank=True,
        default=None,
        verbose_name="Horario semanal",
        help_text="Horario general semanal (claves '0' lunes a '6' domingo) expuesto a la carta pública y al chatbot.",
    )

    class Meta:
        verbose_name = "Restaurante"
        verbose_name_plural = "Restaurantes"

    def __str__(self):
        return self.nombre

    def modulo_activo(self, nombre: str) -> bool:
        """
        Indica si un módulo opcional está habilitado para este restaurante.

        Nombres válidos: 'inventario', 'salones_mesas', 'delivery', 'cajeros'.
        Un nombre desconocido retorna False (fail-closed para el módulo pedido).
        """
        campos = {
            'inventario': 'modulo_inventario',
            'salones_mesas': 'modulo_salones_mesas',
            'delivery': 'modulo_delivery',
            'cajeros': 'modulo_cajeros',
        }
        campo = campos.get(str(nombre or '').strip().lower())
        if campo is None:
            return False
        return bool(getattr(self, campo, True))

    def clean(self):
        super().clean()
        if not self.slug and self.nombre:
            self.slug = slugify(self.nombre)
        elif self.slug:
            self.slug = slugify(self.slug)

    def save(self, *args, **kwargs):
        if not self.slug and self.nombre:
            self.slug = slugify(self.nombre)
        elif self.slug:
            self.slug = slugify(self.slug)
        self.clean()
        super().save(*args, **kwargs)


class CredencialRestaurante(models.Model):
    """
    Credenciales de acceso del local (Nivel 1: sesión de restaurante).
    Se modelan aparte para no alterar la tabla de tenants y mantener la
    separación estricta con la cuenta de administrador (Nivel 2).
    """
    restaurante = models.OneToOneField(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="credenciales",
        verbose_name="Restaurante"
    )
    usuario = models.CharField(max_length=100, unique=True, verbose_name="Usuario del Local")
    password_hash = models.CharField(max_length=128, verbose_name="Contraseña del Local (hash)")
    creado_el = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de Creación")

    objects = models.Manager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Credencial de Restaurante"
        verbose_name_plural = "Credenciales de Restaurante"

    def __str__(self):
        return f"{self.usuario} -> {self.restaurante.nombre}"

    def set_password(self, raw_password):
        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password) -> bool:
        if not self.password_hash:
            return False
        return check_password(raw_password, self.password_hash)


def _crear_restaurante_base(**extra):
    """
    Crea el restaurante 'Mainch' usando solo las columnas del esquema inicial.

    Se usa INSERT explícito (vía ORM cuando el esquema está completo) porque esta
    función puede ejecutarse durante migraciones antiguas que reconstruyen la tabla
    `Menu_restaurante` antes de que existan columnas añadidas después.
    """
    from django.db import connection, transaction, DatabaseError

    datos = {
        "nombre": "Mainch",
        "slug": "mainch",
        "direccion": "Valparaíso, Chile",
        "telefono": "+56 9 1234 5678",
        "activo": True,
        "api_key_delivery": uuid.uuid4().hex,
        "creado_el": timezone.now(),
    }
    datos.update(extra)

    try:
        # Savepoint: si el esquema aún no tiene las columnas nuevas, el fallo no
        # envenena la transacción de la migración en curso.
        with transaction.atomic():
            return Restaurante.objects.create(**datos).pk
    except DatabaseError:
        # Esquema en migración: insertar únicamente las columnas existentes.
        with connection.cursor() as cursor:
            columnas_tabla = {
                col.name
                for col in connection.introspection.get_table_description(
                    cursor, Restaurante._meta.db_table
                )
            }
            datos = {k: v for k, v in datos.items() if k in columnas_tabla}
            columnas = ", ".join(f'"{c}"' for c in datos)
            marcadores = ", ".join(["%s"] * len(datos))
            cursor.execute(
                f'INSERT INTO "{Restaurante._meta.db_table}" ({columnas}) VALUES ({marcadores})',
                list(datos.values()),
            )
            return cursor.lastrowid


def get_default_restaurante():
    """Retorna o crea el restaurante por defecto 'Mainch'.

    La búsqueda usa `values_list('pk')` en lugar de materializar la instancia: esta
    función se usa como `default=` de claves foráneas y Django la evalúa durante
    migraciones antiguas (remake de tablas en SQLite), donde columnas añadidas
    posteriormente aún no existen en la base de datos.
    """
    restaurante_id = (
        Restaurante.objects.filter(slug="mainch").values_list("pk", flat=True).first()
    )
    if restaurante_id is not None:
        return restaurante_id

    return _crear_restaurante_base()


# Modelo para representar cada plato de manera individual
class Plato(models.Model):
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="platos",
        default=get_default_restaurante
    )
    nombre = models.CharField(max_length=100)
    nombre_publico = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text=(
            "Nombre legible para la carta pública y el bot de WhatsApp. "
            "Si queda vacío, se usa nombre."
        ),
    )
    valor = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Precio Base / Salón Local ($)"
    )
    categoria = models.ForeignKey(
        'Categoria',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='platos',
        verbose_name="Categoría"
    )
    descripcion = models.TextField(
        blank=True,
        default="",
        verbose_name="Descripción",
        help_text="Descripción del plato (ingredientes y preparación) para carta y funciones IA."
    )
    numero_carta = models.CharField(
        max_length=16,
        blank=True,
        default="",
        verbose_name="N° de Carta",
        help_text="Código numérico opcional en la carta (ej. 1, 3.1, 3.2, 10.4)."
    )
    activo = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Activo en Carta",
        help_text="Si está desactivado, se oculta del POS pero conserva su historial de ventas."
    )
    visible_en_carta = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Visible en Carta Pública",
        help_text="Si está desactivado, no se publica en la carta web (insumos, extras de POS o platos de temporada)."
    )
    agotado = models.BooleanField(
        default=False,
        verbose_name="Agotado hoy",
        help_text=(
            "Si es True, el plato sigue visible en la carta pública marcado como "
            "agotado hoy y el bot bloquea pedidos sin decir que no se maneja."
        )
    )
    imagen_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        verbose_name="URL de Imagen"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Plato"
        verbose_name_plural = "Platos"
        unique_together = ('restaurante', 'nombre')
        indexes = [
            models.Index(
                fields=['restaurante', 'activo', 'categoria', 'numero_carta', 'nombre'],
                name='plato_rest_act_cat_num_idx',
            ),
        ]

    def __str__(self):
        return self.nombre

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)

    def get_precio_para_canal(self, canal: str) -> float:
        """Devuelve el precio del plato según el canal de venta (Price Tiering)."""
        precio_tier = self.precios_canales.filter(canal=canal, disponible=True).first()
        if precio_tier and precio_tier.precio > 0:
            return float(precio_tier.precio)
        return float(self.valor)

    def get_tier_para_canal(self, canal: str):
        """Devuelve el price tier activo del canal o ``None`` si no existe."""
        return self.precios_canales.filter(canal=canal, disponible=True).first()

    def get_sku_para_canal(self, canal: str) -> str:
        """Devuelve el SKU mapeado para un canal externo o un identificador por defecto."""
        precio_tier = self.precios_canales.filter(canal=canal).first()
        if precio_tier and precio_tier.sku_externo:
            return precio_tier.sku_externo
        return f"PLATO-{self.id}"



# Price Tiering y SKU Mapping por Canal (Local vs Delivery Apps)
class PlatoPrecioCanal(models.Model):
    CANAL_CHOICES = [
        ('Local', 'Local / Mesas'),
        ('UberEats', 'Uber Eats'),
        ('PedidosYa', 'Pedidos Ya'),
        ('Delivery', 'Delivery Propio'),
    ]

    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='precios_canales',
        verbose_name="Restaurante"
    )
    plato = models.ForeignKey(
        Plato,
        on_delete=models.CASCADE,
        related_name='precios_canales'
    )
    canal = models.CharField(max_length=20, choices=CANAL_CHOICES)
    sku_externo = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="SKU Externo en Plataforma",
        help_text="Identificador único en Uber Eats o Pedidos Ya para sincronización automática."
    )
    precio = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Precio en Canal ($)",
        help_text="Precio con recargo de plataforma o precio específico para este canal."
    )
    disponible = models.BooleanField(
        default=True,
        verbose_name="Disponible en este canal"
    )
    tipo_promocion = models.CharField(
        max_length=20,
        choices=PROMO_CHOICES,
        default=PROMO_NINGUNA,
        verbose_name="Tipo de Promoción"
    )
    valor_promocion = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Valor de Promoción",
        help_text="Porcentaje (1-100) o precio promocional según el tipo de promoción."
    )

    # Constantes de promoción accesibles desde la clase.
    PROMO_NINGUNA = PROMO_NINGUNA
    PROMO_2X1 = PROMO_2X1
    PROMO_DESCUENTO_PCT = PROMO_DESCUENTO_PCT
    PROMO_PRECIO_FIJO = PROMO_PRECIO_FIJO
    PROMO_CHOICES = PROMO_CHOICES

    class Meta:
        verbose_name = "Price Tier y Mapeo SKU por Canal"
        verbose_name_plural = "Price Tiers y Mapeos SKU"
        unique_together = ('plato', 'canal')

    def __str__(self):
        return f"{self.plato.nombre} [{self.canal}]: ${self.precio} (SKU: {self.sku_externo or 'N/A'})"

    def clean(self):
        super().clean()
        if self.plato_id and hasattr(self, 'plato') and self.plato:
            if not self.restaurante_id:
                self.restaurante = self.plato.restaurante
            elif self.restaurante_id != self.plato.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El plato '{self.plato.nombre}' pertenece a "
                    f"'{self.plato.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )
        self.valor_promocion = _validar_promocion_canal(
            self.precio, self.tipo_promocion, self.valor_promocion
        )

    def save(self, *args, **kwargs):
        if self.plato_id and hasattr(self, 'plato') and self.plato:
            if not self.restaurante_id:
                self.restaurante = self.plato.restaurante
        self.clean()
        super().save(*args, **kwargs)


# Modelo para representar una promoción (colaciones, combos, etc.)
class Menu(models.Model):
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="menus",
        default=get_default_restaurante
    )
    nombre = models.CharField(max_length=100)
    platos = models.ManyToManyField(Plato)
    precio_menus = models.DecimalField(max_digits=12, decimal_places=2)
    descripcion = models.TextField(
        blank=True,
        default="",
        verbose_name="Descripción",
        help_text="Detalle del combo (porciones y contenido)."
    )
    activo = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Activo",
        help_text="Si está desactivado, se oculta del POS pero conserva su historial de ventas."
    )
    visible_en_carta = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Visible en Carta Pública",
        help_text="Si está desactivado, no se publica en la carta web (promociones internas o de temporada)."
    )
    agotado = models.BooleanField(
        default=False,
        verbose_name="Agotado hoy",
        help_text=(
            "Si es True, el menú/combo aparece como agotado hoy en la carta pública "
            "y el bot bloquea pedidos."
        )
    )
    grupo = models.CharField(
        max_length=40,
        choices=GRUPO_CARTA_CHOICES,
        default="Platillos",
        verbose_name="Sección en Carta"
    )
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")
    imagen_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
        verbose_name="URL de Imagen"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Menú"
        verbose_name_plural = "Menús"

    def __str__(self):
        return self.nombre

    def get_precio_para_canal(self, canal: str) -> Decimal:
        """Devuelve el precio del menú según el canal de venta (Price Tiering)."""
        precio_tier = self.precios_canales.filter(canal=canal, disponible=True).first()
        if precio_tier and precio_tier.precio > 0:
            return precio_tier.precio
        return self.precio_menus

    def get_tier_para_canal(self, canal: str):
        """Devuelve el price tier activo del canal o ``None`` si no existe."""
        return self.precios_canales.filter(canal=canal, disponible=True).first()

    @property
    def precio_real(self):
        if not self.pk:
            return 0
        return sum(plato.valor for plato in self.platos.all())

    @property
    def descuento(self):
        return self.precio_real - self.precio_menus

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        if self.pk:
            if not self.platos.exists():
                raise ValidationError("El menú debe contener al menos un plato.")
            for plato in self.platos.all():
                if plato.restaurante_id != self.restaurante_id:
                    raise ValidationError(
                        f"Contaminación cross-tenant detectada: El plato '{plato.nombre}' pertenece a "
                        f"'{plato.restaurante.nombre}', no al combo del restaurante '{self.restaurante.nombre}'."
                    )

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)


# Price Tiering por Canal para Menús / Combos (espejo de PlatoPrecioCanal)
class MenuPrecioCanal(models.Model):
    CANAL_CHOICES = PlatoPrecioCanal.CANAL_CHOICES

    PROMO_NINGUNA = PROMO_NINGUNA
    PROMO_2X1 = PROMO_2X1
    PROMO_DESCUENTO_PCT = PROMO_DESCUENTO_PCT
    PROMO_PRECIO_FIJO = PROMO_PRECIO_FIJO
    PROMO_CHOICES = PROMO_CHOICES

    restaurante = models.ForeignKey(
        'Restaurante',
        on_delete=models.CASCADE,
        related_name='precios_menus_canales',
        verbose_name="Restaurante"
    )
    menu = models.ForeignKey(
        'Menu',
        on_delete=models.CASCADE,
        related_name='precios_canales'
    )
    canal = models.CharField(max_length=20, choices=CANAL_CHOICES)
    sku_externo = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="SKU Externo en Plataforma"
    )
    precio = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Precio del Menú en Canal ($)"
    )
    disponible = models.BooleanField(
        default=True,
        verbose_name="Disponible en este canal"
    )
    tipo_promocion = models.CharField(
        max_length=20,
        choices=PROMO_CHOICES,
        default=PROMO_NINGUNA,
        verbose_name="Tipo de Promoción"
    )
    valor_promocion = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Valor de Promoción"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Price Tier de Menú por Canal"
        verbose_name_plural = "Price Tiers de Menús por Canal"
        unique_together = ('menu', 'canal')
        indexes = [
            models.Index(
                fields=['restaurante', 'canal', 'menu'],
                name='menu_canal_rest_can_idx',
            ),
        ]

    def __str__(self):
        return f"{self.menu.nombre} [{self.canal}]: ${self.precio}"

    def clean(self):
        super().clean()
        if self.menu_id and hasattr(self, 'menu') and self.menu:
            if not self.restaurante_id:
                self.restaurante = self.menu.restaurante
            elif self.restaurante_id != self.menu.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El menú '{self.menu.nombre}' pertenece a "
                    f"'{self.menu.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )
        if self.precio is not None and self.precio < 0:
            raise ValidationError("El precio del menú en el canal no puede ser negativo.")
        self.valor_promocion = _validar_promocion_canal(
            self.precio, self.tipo_promocion, self.valor_promocion
        )

    def save(self, *args, **kwargs):
        if self.menu_id and hasattr(self, 'menu') and self.menu:
            if not self.restaurante_id:
                self.restaurante = self.menu.restaurante
        if self.tipo_promocion in (PROMO_NINGUNA, PROMO_2X1):
            self.valor_promocion = None
        self.clean()
        super().save(*args, **kwargs)


# Modelo para representar una orden
class Orden(models.Model):
    # Opciones para el estado de la orden
    ESTADO_EN_CURSO = 'En curso'
    ESTADO_COMPLETADA = 'Completada'
    ESTADO_ELIMINADA = 'Eliminada'
    ESTADO_CHOICES = [
        (ESTADO_EN_CURSO, 'En curso'),
        (ESTADO_COMPLETADA, 'Completada'),
        (ESTADO_ELIMINADA, 'Eliminada'),
    ]

    PAGO_CHOICES = [
        ('Efectivo', 'Efectivo'),
        ('Cta.Cte', 'Cuenta Corriente'),
        ('Delivery', 'Delivery'),
        ('Cheque', 'Cheque'),
        ('Junaeb', 'Junaeb'),
        ('Tarj. Crédito', 'Tarjeta de Crédito'),
        ('Tarj. Débito', 'Tarjeta de Débito'),
        ('Transferencia', 'Transferencia'),
    ]
    
    CANAL_LOCAL = 'Local'
    CANAL_WHATSAPP = 'Whatsapp'
    CANAL_UBER_EATS = 'UberEats'
    CANAL_PEDIDOS_YA = 'PedidosYa'
    CANAL_DELIVERY = 'Delivery'

    CANAL_CHOICES = [
        (CANAL_LOCAL, 'Local / Salón'),
        (CANAL_WHATSAPP, 'WhatsApp'),
        (CANAL_UBER_EATS, 'Uber Eats'),
        (CANAL_PEDIDOS_YA, 'Pedidos Ya'),
        (CANAL_DELIVERY, 'Delivery Propio'),
    ]

    # Estados del ciclo de vida de una orden proveniente de Uber Eats Marketplace.
    UBER_STATE_OFFERED = 'OFFERED'
    UBER_STATE_ACCEPTED = 'ACCEPTED'
    UBER_STATE_DENIED = 'DENIED'
    UBER_STATE_READY = 'READY'
    UBER_STATE_HANDED_OFF = 'HANDED_OFF'
    UBER_STATE_SUCCEEDED = 'SUCCEEDED'
    UBER_STATE_CANCELED = 'CANCELED'
    UBER_STATE_FAILED = 'FAILED'

    UBER_STATE_CHOICES = [
        (UBER_STATE_OFFERED, 'Ofrecida'),
        (UBER_STATE_ACCEPTED, 'Aceptada'),
        (UBER_STATE_DENIED, 'Rechazada'),
        (UBER_STATE_READY, 'Lista para retiro'),
        (UBER_STATE_HANDED_OFF, 'Entregada al repartidor'),
        (UBER_STATE_SUCCEEDED, 'Completada con éxito'),
        (UBER_STATE_CANCELED, 'Cancelada'),
        (UBER_STATE_FAILED, 'Fallida'),
    ]

    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="ordenes",
        default=get_default_restaurante
    )
    cliente = models.CharField(max_length=60)
    fecha = models.DateField(auto_now_add=True)
    hora = models.TimeField(auto_now_add=True)
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default=ESTADO_EN_CURSO)
    tipo_pago = models.CharField(max_length=20, choices=PAGO_CHOICES, blank=True, null=True)
    canal_venta = models.CharField(max_length=20, choices=CANAL_CHOICES, default=CANAL_LOCAL)
    tipo_servicio = models.CharField(max_length=20, default='mostrador', verbose_name="Tipo de Servicio")
    mesa = models.ForeignKey(
        'Mesa',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ordenes',
        verbose_name="Mesa"
    )
    monto_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    descuento = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'), blank=True)
    descuento_promocion = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        blank=True,
        verbose_name="Descuento por Promoción de Canal",
        help_text="Descuento automático de promociones por canal (2X1, %, PRECIO_PROMO). "
                  "Se preserva al confirmar la orden para no perder la promoción."
    )
    order_id_externo = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name="ID Externo Delivery (Uber Eats / Pedidos Ya)"
    )
    detalles_entrega = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="Detalles de Entrega / Repartidor"
    )
    stock_descontado = models.BooleanField(
        default=False,
        verbose_name="Stock Descontado",
        help_text="Bandera de idempotencia: True si los insumos de la orden ya fueron deducidos del inventario."
    )
    fecha_completada = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha Completada",
        help_text="Timestamp exacto en que la orden pasó a estado Completada y descontó stock."
    )
    cajero = models.ForeignKey(
        'Cajero',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='ordenes',
        verbose_name="Cajero Responsable"
    )
    turno = models.ForeignKey(
        'TurnoCaja',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='ordenes',
        verbose_name="Turno de Caja"
    )
    emitida_por_admin = models.BooleanField(
        default=False,
        verbose_name="Emitida por Administrador",
        help_text="True si la orden fue creada directamente por el administrador del restaurante sin turno de caja abierto."
    )
    admin_emisor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ordenes_emitidas',
        verbose_name="Administrador Emisor"
    )
    uber_order_state = models.CharField(
        max_length=32,
        choices=UBER_STATE_CHOICES,
        blank=True,
        default='',
        db_index=True,
        verbose_name="Estado Uber Eats"
    )
    uber_display_id = models.CharField(
        max_length=32,
        blank=True,
        default='',
        verbose_name="ID Visible Uber Eats"
    )
    uber_metadata = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Metadata Uber Eats"
    )
    editada = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Indica si la orden fue modificada tras enviarse a cocina."
    )
    veces_editada = models.PositiveIntegerField(
        default=0,
        help_text="Cantidad de ediciones aplicadas a la orden."
    )
    ultima_edicion = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Fecha y hora de la última modificación en curso."
    )
    ultimo_cambio_resumen = models.JSONField(
        default=list,
        blank=True,
        help_text="Detalle estructurado de los cambios de la última edición para la comanda."
    )
    telefono_cliente = models.CharField(
        max_length=40,
        blank=True,
        default='',
        verbose_name="Teléfono del Cliente"
    )
    comanda_impresa_en = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Comanda Impresa En"
    )

    def __str__(self):
        return f"Orden {self.id} - {self.cliente} ({self.canal_venta} - {self.estado})"

    @property
    def es_delivery(self) -> bool:
        """Determina si la comanda proviene de canales de delivery."""
        return self.canal_venta in [self.CANAL_UBER_EATS, self.CANAL_PEDIDOS_YA, self.CANAL_DELIVERY]

    @property
    def es_editable(self) -> bool:
        """Editable solo mientras está En curso, sin stock descontado y sin origen externo."""
        if self.estado != self.ESTADO_EN_CURSO:
            return False
        if self.stock_descontado:
            return False
        if self.canal_venta == self.CANAL_UBER_EATS or bool(self.order_id_externo):
            return False
        return True

    @staticmethod
    def _descuento_seguro(valor):
        """Normaliza un descuento monetario para cálculo: None/negativo/no finito -> 0.00."""
        try:
            raw = Decimal(str(valor if valor is not None else 0))
        except (ValueError, TypeError, InvalidOperation):
            return Decimal('0.00')
        if not raw.is_finite() or raw < 0:
            return Decimal('0.00')
        return raw

    @staticmethod
    def _sanitizar_descuento(valor, max_descuento):
        """Sanitiza un campo monetario de descuento antes de persistir."""
        if valor is None:
            return Decimal('0.00')
        try:
            val = Decimal(str(valor))
        except (ValueError, TypeError, InvalidOperation):
            return Decimal('0.00')
        if not val.is_finite() or val < 0:
            return Decimal('0.00')
        if val > max_descuento:
            return max_descuento
        return val

    def calcular_total(self):
        subtotal = sum(
            (item.subtotal for item in self.items.all()),
            Decimal('0.00')
        )
        descuento_manual = self._descuento_seguro(self.descuento)
        descuento_promo = self._descuento_seguro(self.descuento_promocion)
        total_con_descuento = subtotal - (descuento_manual + descuento_promo)
        total = max(total_con_descuento, Decimal('0.00'))
        return total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    objects = TenantManager()
    all_objects = models.Manager()

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        # Límite máximo representable en DecimalField(max_digits=12, decimal_places=2)
        max_descuento = Decimal('9999999999.99')
        self.descuento = self._sanitizar_descuento(self.descuento, max_descuento)
        self.descuento_promocion = self._sanitizar_descuento(self.descuento_promocion, max_descuento)
        update_fields = kwargs.get('update_fields')
        skip_recalc = getattr(self, '_skip_total_recalc', False)
        if self.pk and not skip_recalc and (update_fields is None or 'monto_total' in update_fields):
            self.monto_total = self.calcular_total()
        # La bandera de idempotencia aplica solo a este save().
        self._skip_total_recalc = False
        super().save(*args, **kwargs)

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Orden"
        verbose_name_plural = "Órdenes"
        indexes = [
            models.Index(fields=['restaurante', 'estado', 'fecha', 'hora'], name='ord_rest_est_fech_hr_idx'),
            models.Index(fields=['restaurante', 'fecha', 'hora'], name='ord_rest_fech_hr_idx'),
            models.Index(fields=['restaurante', 'turno', 'estado'], name='ord_rest_turn_est_idx'),
            models.Index(fields=['restaurante', 'canal_venta', 'fecha'], name='ord_rest_can_fech_idx'),
            models.Index(fields=['restaurante', 'order_id_externo'], name='ord_rest_ext_id_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['restaurante', 'canal_venta', 'order_id_externo'],
                condition=models.Q(order_id_externo__isnull=False) & ~models.Q(order_id_externo=''),
                name='uniq_orden_rest_canal_ext_id'
            ),
        ]

# Modelo para representar los ítems de una orden
class OrdenItem(models.Model):
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='orden_items',
        verbose_name="Restaurante"
    )
    orden = models.ForeignKey(Orden, on_delete=models.CASCADE, related_name='items')
    plato = models.ForeignKey(Plato, on_delete=models.CASCADE, null=True, blank=True)
    menu = models.ForeignKey(Menu, on_delete=models.CASCADE, null=True, blank=True)
    cantidad = models.PositiveIntegerField(default=1)
    precio_unitario = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Precio Unitario Venta ($)",
        help_text="Precio congelado al momento de la venta respetando Price Tier del canal."
    )
    notas = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Notas del Ítem"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Ítem de Orden"
        verbose_name_plural = "Ítems de Orden"
        indexes = [
            models.Index(fields=['orden', 'plato'], name='orditem_ord_plato_idx'),
            models.Index(fields=['orden', 'menu'], name='orditem_ord_menu_idx'),
        ]

    def __str__(self):
        if self.plato:
            return f"{self.cantidad}x {self.plato.nombre}"
        elif self.menu:
            return f"{self.cantidad}x {self.menu.nombre}"
        return "Item sin plato ni menú"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.restaurante_id:
            if self.orden_id and hasattr(self, 'orden') and self.orden:
                self.restaurante = self.orden.restaurante
            elif self.plato_id and hasattr(self, 'plato') and self.plato:
                self.restaurante = self.plato.restaurante
            elif self.menu_id and hasattr(self, 'menu') and self.menu:
                self.restaurante = self.menu.restaurante

    def clean(self):
        super().clean()
        if self.orden_id and hasattr(self, 'orden') and self.orden:
            if self.restaurante_id and self.restaurante_id != self.orden.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El item está asignado al restaurante ID {self.restaurante_id}, "
                    f"pero la orden #{self.orden.id} pertenece al restaurante ID {self.orden.restaurante_id}."
                )
        if self.plato_id and self.menu_id:
            raise ValidationError("El item de orden no puede tener simultáneamente plato y menú/combo.")

        if self.plato_id and hasattr(self, 'plato') and self.plato:
            if self.restaurante_id and self.plato.restaurante_id != self.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El plato '{self.plato.nombre}' "
                    f"pertenece a '{self.plato.restaurante.nombre}', no a '{self.restaurante.nombre}'."
                )

        if self.menu_id and hasattr(self, 'menu') and self.menu:
            if self.restaurante_id and self.menu.restaurante_id != self.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El menú '{self.menu.nombre}' "
                    f"pertenece a '{self.menu.restaurante.nombre}', no a '{self.restaurante.nombre}'."
                )

    def save(self, *args, **kwargs):
        if self.orden_id and hasattr(self, 'orden') and self.orden:
            self.restaurante = self.orden.restaurante
        elif not self.restaurante_id:
            if self.plato_id and hasattr(self, 'plato') and self.plato:
                self.restaurante = self.plato.restaurante
            elif self.menu_id and hasattr(self, 'menu') and self.menu:
                self.restaurante = self.menu.restaurante
            else:
                self.restaurante_id = get_default_restaurante()

        if not self.precio_unitario or self.precio_unitario <= 0:
            if self.plato:
                # Tomar price tier si la orden ya tiene canal
                if self.orden_id and hasattr(self.orden, 'canal_venta'):
                    self.precio_unitario = self.plato.get_precio_para_canal(self.orden.canal_venta)
                else:
                    self.precio_unitario = self.plato.valor
            elif self.menu:
                if self.orden_id and hasattr(self.orden, 'canal_venta'):
                    self.precio_unitario = self.menu.get_precio_para_canal(self.orden.canal_venta)
                else:
                    self.precio_unitario = self.menu.precio_menus

        self.clean()
        super().save(*args, **kwargs)

    @property
    def subtotal(self):
        unit_price = self.precio_unitario
        if not unit_price or unit_price <= 0:
            if self.plato:
                unit_price = self.plato.valor
            elif self.menu:
                unit_price = self.menu.precio_menus
            else:
                unit_price = 0
        return self.cantidad * unit_price




# ==============================================================================
# INVENTORY & ESCANDALLO (RECETAS) DATA MODELS - MILESTONE 2
# ==============================================================================

class Insumo(models.Model):
    """
    Representa una materia prima o insumo unitario en el inventario del restaurante.
    Soporta unidades de medida culinarias, stocks de seguridad y costeo unitario.
    """
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="insumos",
        default=get_default_restaurante
    )
    UNIDAD_KG = 'kg'
    UNIDAD_G = 'g'
    UNIDAD_LT = 'lt'
    UNIDAD_ML = 'ml'
    UNIDAD_UN = 'un'

    UNIDAD_CHOICES = [
        (UNIDAD_KG, 'Kilogramos (kg)'),
        (UNIDAD_G, 'Gramos (g)'),
        (UNIDAD_LT, 'Litros (lt)'),
        (UNIDAD_ML, 'Mililitros (ml)'),
        (UNIDAD_UN, 'Unidades (un)'),
    ]

    codigo = models.CharField(
        max_length=50,
        verbose_name="Código Insumo",
        help_text="Identificador único o SKU del insumo en el restaurante (ej: INS-001, INS-PAN)."
    )
    nombre = models.CharField(
        max_length=100,
        verbose_name="Nombre del Insumo"
    )
    unidad_medida = models.CharField(
        max_length=10,
        choices=UNIDAD_CHOICES,
        default=UNIDAD_UN,
        verbose_name="Unidad de Medida"
    )
    stock_actual = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000'),
        verbose_name="Stock Actual",
        help_text="Permite valores negativos para continuidad operativa en cocina."
    )
    stock_minimo = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000'),
        verbose_name="Stock Mínimo / Seguridad"
    )
    costo_unitario = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000'),
        verbose_name="Costo Unitario ($)"
    )
    activo = models.BooleanField(
        default=True,
        verbose_name="Activo",
        help_text="Permite borrado lógico (soft-delete) de insumos descontinuados."
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Insumo"
        verbose_name_plural = "Insumos"
        ordering = ['nombre']
        unique_together = ('restaurante', 'codigo')
        constraints = [
            models.UniqueConstraint(
                fields=['restaurante', 'codigo'],
                name='unique_restaurante_insumo_codigo'
            )
        ]

    def __str__(self):
        return f"{self.codigo} - {self.nombre}"

    @property
    def esta_bajo_minimo(self) -> bool:
        """Determina si el insumo está estrictamente bajo el umbral de seguridad (TC-B02-25)."""
        return self.stock_actual < self.stock_minimo

    def clean(self):
        super().clean()
        if self.codigo:
            self.codigo = self.codigo.strip().upper()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        existing = Insumo.objects.filter(
            restaurante_id=self.restaurante_id,
            codigo__iexact=self.codigo
        )
        if self.pk:
            existing = existing.exclude(pk=self.pk)
        if existing.exists():
            raise ValidationError(
                f"Ya existe un insumo con el código '{self.codigo}' en este restaurante."
            )

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        if self.codigo:
            self.codigo = self.codigo.strip().upper()
        self.clean()
        super().save(*args, **kwargs)



class RecetaItem(models.Model):
    """
    Representa el escandallo (Bill of Materials) vinculando un Plato con un Insumo.
    Define la cantidad requerida de materia prima para preparar una porción del plato.
    """
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='receta_items',
        verbose_name="Restaurante"
    )
    plato = models.ForeignKey(
        Plato,
        on_delete=models.CASCADE,
        related_name='receta_items',
        verbose_name="Plato"
    )
    insumo = models.ForeignKey(
        Insumo,
        on_delete=models.CASCADE,
        related_name='receta_items',
        verbose_name="Insumo"
    )
    cantidad = models.DecimalField(
        max_digits=10,
        decimal_places=3,
        verbose_name="Cantidad Requerida",
        help_text="Cantidad requerida en la unidad_medida del insumo (ej: 0.150 kg)."
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Ítem de Receta / Escandallo"
        verbose_name_plural = "Ítems de Receta / Escandallo"
        unique_together = ('plato', 'insumo')
        constraints = [
            models.UniqueConstraint(
                fields=['plato', 'insumo'],
                name='unique_plato_insumo_receta'
            )
        ]
        ordering = ['plato', 'insumo']

    def __str__(self):
        try:
            plato = self.plato
            plato_nombre = plato.nombre if plato and hasattr(plato, 'nombre') else 'Plato no especificado'
        except (AttributeError, ObjectDoesNotExist):
            plato_nombre = 'Plato no especificado'

        try:
            insumo = self.insumo
            insumo_nombre = insumo.nombre if insumo and hasattr(insumo, 'nombre') else 'Insumo no especificado'
            unidad = f" {insumo.unidad_medida}" if insumo and hasattr(insumo, 'unidad_medida') and insumo.unidad_medida else ""
        except (AttributeError, ObjectDoesNotExist):
            insumo_nombre = 'Insumo no especificado'
            unidad = ""

        cantidad_str = f"{self.cantidad}{unidad}" if self.cantidad is not None else "0"
        return f"{plato_nombre} -> {cantidad_str} de {insumo_nombre}"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.restaurante_id:
            if self.plato_id and hasattr(self, 'plato') and self.plato:
                self.restaurante = self.plato.restaurante
            elif self.insumo_id and hasattr(self, 'insumo') and self.insumo:
                self.restaurante = self.insumo.restaurante

    def clean(self):
        super().clean()
        if self.plato_id and hasattr(self, 'plato') and self.plato:
            if not self.restaurante_id:
                self.restaurante = self.plato.restaurante
            elif self.restaurante_id != self.plato.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El plato '{self.plato.nombre}' pertenece a "
                    f"'{self.plato.restaurante.nombre}', pero la receta pertenece a '{self.restaurante.nombre}'."
                )

        if self.insumo_id and hasattr(self, 'insumo') and self.insumo:
            if not self.restaurante_id:
                self.restaurante = self.insumo.restaurante
            elif self.restaurante_id != self.insumo.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El insumo '{self.insumo.nombre}' pertenece a "
                    f"'{self.insumo.restaurante.nombre}', pero la receta pertenece a '{self.restaurante.nombre}'."
                )

        if self.cantidad is not None and self.cantidad <= Decimal('0.000'):
            raise ValidationError("La cantidad requerida de insumo en la receta debe ser mayor a 0.")

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            if self.plato_id and hasattr(self, 'plato') and self.plato:
                self.restaurante = self.plato.restaurante
            elif self.insumo_id and hasattr(self, 'insumo') and self.insumo:
                self.restaurante = self.insumo.restaurante
            else:
                self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)


class MovimientoStock(models.Model):
    """
    Kardex auditable e inmutable para registrar cada alteración en los niveles de inventario.
    Guarda snapshots antes/después para auditoría estricta y reconciliación contable.
    """
    TIPO_CONSUMO_ORDEN = 'CONSUMO_ORDEN'
    TIPO_INGRESO_COMPRA = 'INGRESO_COMPRA'
    TIPO_AJUSTE_MANUAL = 'AJUSTE_MANUAL'
    TIPO_MERMA = 'MERMA'
    TIPO_MERMA_DESPERDICIO = 'MERMA_DESPERDICIO'

    TIPO_CHOICES = [
        (TIPO_CONSUMO_ORDEN, 'Consumo por Orden'),
        (TIPO_INGRESO_COMPRA, 'Ingreso por Compra / Reabastecimiento'),
        (TIPO_AJUSTE_MANUAL, 'Ajuste Manual'),
        (TIPO_MERMA, 'Merma / Desperdicio'),
        (TIPO_MERMA_DESPERDICIO, 'Merma / Desperdicio (Alias Extendido)'),
    ]

    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='movimientos_stock',
        verbose_name="Restaurante"
    )
    insumo = models.ForeignKey(
        Insumo,
        on_delete=models.CASCADE,
        related_name='movimientos',
        verbose_name="Insumo"
    )
    tipo = models.CharField(
        max_length=30,
        choices=TIPO_CHOICES,
        verbose_name="Tipo de Movimiento"
    )
    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        verbose_name="Cantidad Afectada",
        help_text="Cantidad absoluta movida (ej: 0.500 kg)."
    )
    stock_anterior = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        verbose_name="Stock Anterior"
    )
    stock_nuevo = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        verbose_name="Stock Nuevo"
    )
    orden = models.ForeignKey(
        Orden,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='movimientos_stock',
        verbose_name="Orden Asociada",
        help_text="Nulo si el movimiento proviene de compras o ajustes manuales."
    )
    fecha_hora = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha y Hora de Registro"
    )
    notas = models.TextField(
        blank=True,
        default='',
        verbose_name="Notas de Auditoría"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Movimiento de Stock (Kardex)"
        verbose_name_plural = "Movimientos de Stock (Kardex)"
        ordering = ['-fecha_hora', '-id']
        indexes = [
            models.Index(fields=['restaurante', '-fecha_hora', '-id'], name='mov_rest_fh_id_idx'),
            models.Index(fields=['restaurante', 'tipo', '-fecha_hora'], name='mov_rest_tipo_fh_idx'),
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.restaurante_id:
            if self.orden_id and hasattr(self, 'orden') and self.orden:
                self.restaurante = self.orden.restaurante
            elif self.insumo_id and hasattr(self, 'insumo') and self.insumo:
                self.restaurante = self.insumo.restaurante

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            if self.orden_id and hasattr(self, 'orden') and self.orden:
                self.restaurante = self.orden.restaurante
            elif self.insumo_id and hasattr(self, 'insumo') and self.insumo:
                self.restaurante = self.insumo.restaurante

        if self.insumo_id and hasattr(self, 'insumo') and self.insumo and self.restaurante_id and self.insumo.restaurante_id != self.restaurante_id:
            raise ValidationError(
                f"Contaminación cross-tenant detectada: El insumo '{self.insumo.nombre}' pertenece a "
                f"'{self.insumo.restaurante.nombre}', pero el movimiento Kardex está asignado a '{self.restaurante.nombre}'."
            )

        if self.orden_id and hasattr(self, 'orden') and self.orden and self.restaurante_id and self.orden.restaurante_id != self.restaurante_id:
            raise ValidationError(
                f"Contaminación cross-tenant detectada: La orden #{self.orden.id} pertenece a "
                f"'{self.orden.restaurante.nombre}', pero el movimiento Kardex está asignado a '{self.restaurante.nombre}'."
            )

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            if self.orden_id and hasattr(self, 'orden') and self.orden:
                self.restaurante = self.orden.restaurante
            elif self.insumo_id and hasattr(self, 'insumo') and self.insumo:
                self.restaurante = self.insumo.restaurante
            else:
                self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self):
        # 1. Manejo seguro de fecha_hora (localizada en zona horaria si es aware)
        if self.fecha_hora:
            dt = timezone.localtime(self.fecha_hora) if timezone.is_aware(self.fecha_hora) else self.fecha_hora
            fecha_str = dt.strftime('%Y-%m-%d %H:%M')
        else:
            fecha_str = 'Sin fecha'

        # 2. Identificador de persistencia (distingue instancias en memoria de registros guardados)
        id_str = f"#{self.id}" if self.id else "#Nuevo"

        # 3. Acceso seguro a relación ForeignKey con Insumo (evita RelatedObjectDoesNotExist / ObjectDoesNotExist)
        try:
            insumo = self.insumo
            insumo_nombre = insumo.nombre if insumo and hasattr(insumo, 'nombre') else 'Sin insumo'
            unidad = f" {insumo.unidad_medida}" if insumo and hasattr(insumo, 'unidad_medida') and insumo.unidad_medida else ""
        except (AttributeError, ObjectDoesNotExist):
            insumo_nombre = 'Sin insumo'
            unidad = ""

        # 4. Manejo seguro de cantidad y tipo de movimiento
        cantidad_str = f"{self.cantidad}{unidad}" if self.cantidad is not None else "0"
        tipo_str = self.tipo or "MOVIMIENTO"

        return f"[{fecha_str}] {id_str} {tipo_str}: {insumo_nombre} ({cantidad_str})"


# ==============================================================================
# LAYER 1: RESTAURANT TERMINAL PERSISTENCE & HARDWARE PAIRING (M7)
# ==============================================================================

class Terminal(models.Model):
    """
    Representa un dispositivo físico (PC POS, Tablet, KDS Cocina) autorizado
    para operar en un restaurante determinado dentro de la Capa 1 de seguridad.
    """
    TIPO_POS = 'POS'
    TIPO_KDS = 'KDS'
    TIPO_MOSTRADOR = 'MOSTRADOR'
    TIPO_CHOICES = [
        (TIPO_POS, 'Punto de Venta (POS)'),
        (TIPO_KDS, 'Pantalla de Cocina (KDS)'),
        (TIPO_MOSTRADOR, 'Terminal Mostrador / Cobro'),
    ]

    IMPRESION_MODO_WEBUSB = 'webusb'
    IMPRESION_MODO_SERIAL = 'serial'
    IMPRESION_MODO_SPOOLER = 'spooler'
    IMPRESION_MODO_DESACTIVADO = 'disabled'
    IMPRESION_MODO_CHOICES = [
        (IMPRESION_MODO_WEBUSB, 'WebUSB Directo (Térmica USB)'),
        (IMPRESION_MODO_SERIAL, 'Web Serial / COM'),
        (IMPRESION_MODO_SPOOLER, 'Navegador Estándar (window.print)'),
        (IMPRESION_MODO_DESACTIVADO, 'Desactivada'),
    ]

    ANCHO_PAPEL_58MM = '58mm'
    ANCHO_PAPEL_80MM = '80mm'
    ANCHO_PAPEL_CHOICES = [
        (ANCHO_PAPEL_58MM, '58 mm (Estándar chica)'),
        (ANCHO_PAPEL_80MM, '80 mm (Estándar grande)'),
    ]

    restaurante = models.ForeignKey(
        'Restaurante',
        on_delete=models.CASCADE,
        related_name="terminales",
        verbose_name="Restaurante"
    )
    uuid = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        db_index=True,
        verbose_name="UUID Único de Dispositivo"
    )
    nombre = models.CharField(
        max_length=100,
        default="Terminal Mostrador 1",
        verbose_name="Nombre de la Terminal"
    )
    tipo = models.CharField(
        max_length=20,
        choices=TIPO_CHOICES,
        default=TIPO_POS,
        verbose_name="Tipo de Terminal"
    )
    activo = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name="Activo",
        help_text="Permite la revocación instantánea en caso de extravío o robo del dispositivo."
    )
    ultimo_acceso = models.DateTimeField(
        auto_now=True,
        verbose_name="Última Actividad"
    )
    ip_registro = models.GenericIPAddressField(
        null=True,
        blank=True,
        verbose_name="IP de Activación"
    )
    user_agent = models.TextField(
        blank=True,
        default="",
        verbose_name="User Agent del Dispositivo"
    )

    # Configuraciones de Hardware / Impresión asociadas al dispositivo (Terminal)
    impresion_modo = models.CharField(
        max_length=20,
        choices=IMPRESION_MODO_CHOICES,
        default=IMPRESION_MODO_WEBUSB,
        verbose_name="Modo de Impresión"
    )
    auto_imprimir_comanda = models.BooleanField(
        default=True,
        verbose_name="Auto-imprimir al crear orden",
        help_text="Imprime la comanda inmediatamente en la impresora térmica al confirmar el pedido."
    )
    ancho_papel = models.CharField(
        max_length=10,
        choices=ANCHO_PAPEL_CHOICES,
        default=ANCHO_PAPEL_58MM,
        verbose_name="Ancho de Papel"
    )
    usb_vendor_id = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="USB Vendor ID (Decimal)"
    )
    usb_product_id = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="USB Product ID (Decimal)"
    )
    impresora_alias = models.CharField(
        max_length=150,
        blank=True,
        default="",
        verbose_name="Nombre / Alias de la Impresora Vinculada"
    )

    creado_el = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de Activación"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Terminal de Restaurante"
        verbose_name_plural = "Terminales de Restaurante"
        ordering = ['restaurante', 'nombre']

    def __str__(self):
        return f"{self.nombre} ({self.restaurante.nombre}) [{'Activa' if self.activo else 'Revocada'}]"


# ==============================================================================
# LAYER 2: STAFF & SHIFT MANAGEMENT (PIN SECURITY & ARQUEO DE CAJA) - M7
# ==============================================================================

class Cajero(models.Model):
    """Personal de caja asignado a un restaurante específico para desbloqueo por PIN."""
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="cajeros",
        verbose_name="Restaurante"
    )
    user = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="perfil_cajero"
    )
    nombre = models.CharField(max_length=100, verbose_name="Nombre")
    codigo_empleado = models.CharField(
        max_length=20,
        blank=True,
        verbose_name="Código de Empleado"
    )
    pin_hash = models.CharField(
        max_length=128,
        help_text="Hash PBKDF2 del PIN numérico de 4 dígitos"
    )
    activo = models.BooleanField(default=True, db_index=True, verbose_name="Activo")
    intentos_fallidos = models.PositiveSmallIntegerField(
        default=0,
        verbose_name="Intentos Fallidos Consecutivos"
    )
    bloqueado_hasta = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Bloqueado Hasta"
    )
    creado_el = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de Creación")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Cajero"
        verbose_name_plural = "Cajeros"
        ordering = ["nombre"]
        unique_together = ('restaurante', 'codigo_empleado')

    def __str__(self):
        return f"{self.nombre} ({self.restaurante.nombre})"

    def set_pin(self, raw_pin: str):
        raw_pin_str = str(raw_pin).strip()
        if not raw_pin_str.isdigit() or len(raw_pin_str) != 4:
            raise ValidationError("El PIN debe constar exactamente de 4 dígitos numéricos.")
        self.pin_hash = make_password(raw_pin_str)

    def check_pin(self, raw_pin: str) -> bool:
        if not self.activo:
            return False
        return check_password(str(raw_pin).strip(), self.pin_hash)

    def is_locked(self) -> bool:
        if self.bloqueado_hasta and timezone.now() < self.bloqueado_hasta:
            return True
        return False

    def segundos_bloqueo_restantes(self) -> int:
        if not self.is_locked():
            return 0
        diff = (self.bloqueado_hasta - timezone.now()).total_seconds()
        return max(0, int(diff))

    def registrar_intento_fallido(self) -> tuple:
        """Incrementa intentos fallidos. Al 5to intento, bloquea por 60s."""
        self.intentos_fallidos += 1
        bloqueado = False
        segundos = 0
        if self.intentos_fallidos >= 5:
            self.bloqueado_hasta = timezone.now() + timezone.timedelta(seconds=60)
            bloqueado = True
            segundos = 60
        self.save(update_fields=['intentos_fallidos', 'bloqueado_hasta'])
        return bloqueado, self.intentos_fallidos, segundos

    def limpiar_intentos_fallidos(self):
        self.intentos_fallidos = 0
        self.bloqueado_hasta = None
        self.save(update_fields=['intentos_fallidos', 'bloqueado_hasta'])


class PerfilAdministrador(models.Model):
    """
    Vinculación unívoca entre un usuario administrador y su restaurante (tenant).

    Se modela como tabla separada (en lugar de añadir una columna a `Restaurante`)
    para no alterar el esquema de la tabla de tenants y evitar interacciones con
    los defaults callables (`get_default_restaurante`) usados en migraciones históricas.
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="perfil_administrador",
        verbose_name="Usuario Administrador"
    )
    restaurante = models.OneToOneField(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="perfil_administrador",
        verbose_name="Restaurante Asociado"
    )
    creado_el = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de Vinculación")

    objects = models.Manager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Perfil de Administrador"
        verbose_name_plural = "Perfiles de Administrador"

    def __str__(self):
        return f"{self.user.username} -> {self.restaurante.nombre}"


def get_restaurante_de_usuario(user):
    """Retorna el restaurante asociado de forma unívoca a un usuario admin (o None)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    try:
        return user.perfil_administrador.restaurante
    except PerfilAdministrador.DoesNotExist:
        return None


class TurnoCaja(models.Model):
    """Registro auditable de apertura, operaciones y arqueo de caja."""
    ESTADO_ABIERTO = 'ABIERTO'
    ESTADO_CERRADO = 'CERRADO'
    ESTADO_FORZADO_SUPERVISOR = 'FORZADO_SUPERVISOR'
    ESTADO_CHOICES = [
        (ESTADO_ABIERTO, 'Abierto'),
        (ESTADO_CERRADO, 'Cerrado'),
        (ESTADO_FORZADO_SUPERVISOR, 'Forzado por Supervisor'),
    ]

    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name="turnos_caja",
        verbose_name="Restaurante"
    )
    cajero = models.ForeignKey(
        Cajero,
        on_delete=models.PROTECT,
        related_name="turnos",
        verbose_name="Cajero"
    )
    fecha_apertura = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de Apertura")
    fecha_cierre = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de Cierre")
    estado = models.CharField(
        max_length=25,
        choices=ESTADO_CHOICES,
        default=ESTADO_ABIERTO,
        db_index=True,
        verbose_name="Estado del Turno"
    )
    monto_inicial = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Monto Inicial en Efectivo (Apertura)"
    )
    monto_final_declarado = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Monto Final Declarado (Cierre)"
    )
    diferencia_arqueo = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Diferencia de Arqueo (Sobrante/Faltante)"
    )
    observaciones = models.TextField(blank=True, default="", verbose_name="Observaciones")
    cerrado_por_supervisor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="turnos_forzados_supervisor",
        verbose_name="Cerrado por Supervisor"
    )
    motivo_cierre_forzado = models.TextField(blank=True, default="", verbose_name="Motivo Cierre Forzado")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Turno de Caja"
        verbose_name_plural = "Turnos de Caja"
        ordering = ['-fecha_apertura']
        indexes = [
            models.Index(fields=['restaurante', 'cajero', 'estado'], name='turno_rest_caj_est_idx'),
            models.Index(fields=['restaurante', 'estado', '-fecha_apertura'], name='turno_rest_est_ap_idx'),
        ]

    def __str__(self):
        return f"Turno #{self.id} - {self.cajero.nombre} ({self.estado})"

    def clean(self):
        super().clean()
        if self.estado == self.ESTADO_ABIERTO and self.cajero_id:
            abiertos = TurnoCaja.all_objects.filter(
                cajero_id=self.cajero_id,
                estado=self.ESTADO_ABIERTO
            )
            if self.pk:
                abiertos = abiertos.exclude(pk=self.pk)
            if abiertos.exists():
                cajero_nombre = self.cajero.nombre if hasattr(self, 'cajero') and self.cajero else f"ID {self.cajero_id}"
                raise ValidationError(f"El cajero '{cajero_nombre}' ya posee un turno de caja abierto (Turno #{abiertos.first().id}).")

    def calcular_ventas_efectivo(self) -> Decimal:
        from django.db.models import Sum
        ventas = self.ordenes.filter(
            tipo_pago__iexact='Efectivo'
        ).exclude(estado=Orden.ESTADO_ELIMINADA).aggregate(total=Sum('monto_total'))['total'] or 0.0
        return Decimal(str(round(ventas, 2)))

    def calcular_monto_esperado(self) -> Decimal:
        return Decimal(str(self.monto_inicial)) + self.calcular_ventas_efectivo()

    def calcular_diferencia(self, monto_declarado) -> Decimal:
        return Decimal(str(monto_declarado)) - self.calcular_monto_esperado()


class ConfiguracionRestaurante(models.Model):
    """
    Configuración de integraciones de delivery y credenciales sensibles por restaurante (Milestone M8).
    Almacena API keys de UberEats, PedidosYa, Rappi y webhooks cifrados en reposo mediante Fernet.
    """
    restaurante = models.OneToOneField(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='configuracion',
        verbose_name="Restaurante"
    )
    credenciales_cifradas = models.TextField(
        blank=True,
        default="",
        verbose_name="Credenciales Cifradas (Fernet Payload)"
    )
    permite_delivery = models.BooleanField(
        default=True,
        verbose_name="Permitir Integraciones Delivery"
    )
    actualizado_en = models.DateTimeField(
        auto_now=True,
        verbose_name="Última Actualización"
    )

    objects = models.Manager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Configuración de Restaurante"
        verbose_name_plural = "Configuraciones de Restaurantes"

    def __str__(self):
        return f"Configuración - {self.restaurante.nombre}"

    def get_credenciales(self) -> dict:
        """Descifra y retorna el diccionario de credenciales sensibles en memoria."""
        from Menu.encryption import decrypt_data
        if not self.credenciales_cifradas:
            return {}
        try:
            data = decrypt_data(self.credenciales_cifradas, return_json=True)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def set_credenciales(self, credenciales: dict) -> None:
        """Cifra y almacena el diccionario de credenciales en el campo credenciales_cifradas."""
        from Menu.encryption import encrypt_data
        if not credenciales:
            self.credenciales_cifradas = ""
        else:
            self.credenciales_cifradas = encrypt_data(credenciales)

    def get_api_key(self, proveedor: str) -> str:
        """Obtiene la clave para un proveedor específico (ej. ubereats, pedidosya, rappi)."""
        creds = self.get_credenciales()
        return creds.get(proveedor.lower(), "")


class IntegracionUberEats(models.Model):
    """
    Configuración de la integración con Uber Eats Marketplace por restaurante (Fase 1 - MVP).
    Almacena credenciales propias del local cifradas en reposo (Fernet) y el estado
    operativo de la tienda en la plataforma de Uber.
    """
    ESTADO_ONLINE = 'ONLINE'
    ESTADO_OFFLINE = 'OFFLINE'
    ESTADO_TIENDA_CHOICES = [
        (ESTADO_ONLINE, 'En línea'),
        (ESTADO_OFFLINE, 'Fuera de línea'),
    ]

    restaurante = models.OneToOneField(
        'Restaurante',
        on_delete=models.CASCADE,
        related_name='integracion_uber_eats',
        verbose_name="Restaurante"
    )
    uber_store_id = models.CharField(
        max_length=128,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Store ID Uber Eats"
    )
    activa = models.BooleanField(default=False, verbose_name="Integración Activa")
    sandbox_mode = models.BooleanField(default=True, verbose_name="Modo Sandbox")
    auto_aceptar_ordenes = models.BooleanField(
        default=False,
        verbose_name="Aceptar órdenes automáticamente"
    )
    sincronizar_estado_con_turno = models.BooleanField(
        default=True,
        verbose_name="Sincronizar estado de tienda con turno de caja"
    )
    tiempo_preparacion_minutos = models.PositiveSmallIntegerField(
        default=20,
        verbose_name="Tiempo de preparación (minutos)"
    )
    estado_tienda_uber = models.CharField(
        max_length=16,
        choices=ESTADO_TIENDA_CHOICES,
        default=ESTADO_OFFLINE,
        verbose_name="Estado de la tienda en Uber"
    )
    pausada_hasta = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Pausada hasta"
    )
    credenciales_cifradas = models.TextField(
        blank=True,
        default="",
        verbose_name="Credenciales Cifradas (Fernet Payload)"
    )
    ultima_sincronizacion = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Última Sincronización"
    )
    ultimo_error = models.TextField(blank=True, default="", verbose_name="Último Error")
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")
    actualizado_en = models.DateTimeField(auto_now=True, verbose_name="Actualizado en")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Integración Uber Eats"
        verbose_name_plural = "Integraciones Uber Eats"

    def __str__(self):
        return f"Uber Eats - {self.restaurante.nombre}"

    @staticmethod
    def _normalizar_store_id(valor):
        """Convierte cadenas vacías o solo espacios en None para no colisionar en el unique."""
        if valor is None:
            return None
        normalizado = str(valor).strip()
        return normalizado or None

    def clean(self):
        super().clean()
        self.uber_store_id = self._normalizar_store_id(self.uber_store_id)

    def save(self, *args, **kwargs):
        self.uber_store_id = self._normalizar_store_id(self.uber_store_id)
        super().save(*args, **kwargs)

    def set_credenciales(self, data: dict) -> None:
        """Cifra y almacena el diccionario de credenciales en el campo credenciales_cifradas."""
        if not data:
            self.credenciales_cifradas = ""
            return
        from Menu.encryption import encrypt_data
        self.credenciales_cifradas = encrypt_data(data)

    def get_credenciales(self) -> dict:
        """Descifra y retorna el diccionario de credenciales sensibles en memoria."""
        if not self.credenciales_cifradas:
            return {}
        from Menu.encryption import decrypt_data
        try:
            data = decrypt_data(self.credenciales_cifradas, return_json=True)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @property
    def tiene_credenciales_propias(self) -> bool:
        """True si el restaurante configuró credenciales propias de Uber Eats."""
        return bool(self.credenciales_cifradas)


class IntegracionWhatsApp(models.Model):
    """
    Configuración de la integración con el bot de WhatsApp por restaurante.

    Almacena el `key_id` público de identificación y el `webhook_secret` cifrado
    en reposo con Fernet (mismo patrón que `IntegracionUberEats`).
    """
    restaurante = models.OneToOneField(
        'Restaurante',
        on_delete=models.CASCADE,
        related_name='integracion_whatsapp',
        verbose_name="Restaurante"
    )
    activo = models.BooleanField(default=False, verbose_name="Integración Activa")
    key_id = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        blank=True,
        default='',
        verbose_name="Key ID"
    )
    credenciales_cifradas = models.TextField(
        blank=True,
        default='',
        verbose_name="Credenciales Cifradas (Fernet Payload)"
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")
    actualizado_en = models.DateTimeField(auto_now=True, verbose_name="Actualizado en")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Integración WhatsApp"
        verbose_name_plural = "Integraciones WhatsApp"

    def __str__(self):
        return f"WhatsApp - {self.restaurante.nombre}"

    def save(self, *args, **kwargs):
        # El unique de key_id no admite múltiples cadenas vacías.
        if not self.key_id:
            self.key_id = f"wa_{secrets.token_hex(16)}"
        super().save(*args, **kwargs)

    def set_webhook_secret(self, secret: str) -> None:
        """Cifra y almacena el webhook secret en el campo credenciales_cifradas."""
        if not secret:
            self.credenciales_cifradas = ""
            return
        from Menu.encryption import encrypt_data
        self.credenciales_cifradas = encrypt_data({"webhook_secret": secret})

    def get_webhook_secret(self) -> str:
        """Descifra y retorna el webhook secret; devuelve "" si no existe o es inválido."""
        if not self.credenciales_cifradas:
            return ""
        from Menu.encryption import decrypt_data
        try:
            data = decrypt_data(self.credenciales_cifradas, return_json=True)
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        return str(data.get("webhook_secret", "") or "")

    def generar_credenciales(self, activar: bool = True):
        """Genera un nuevo par (key_id, webhook_secret), cifra el secret y persiste."""
        key_id = f"wa_{secrets.token_hex(16)}"
        raw_secret = secrets.token_hex(32)
        self.key_id = key_id
        self.set_webhook_secret(raw_secret)
        self.activo = activar
        self.save()
        return key_id, raw_secret

    @property
    def tiene_credenciales_propias(self) -> bool:
        """True si el restaurante tiene un webhook secret configurado."""
        return bool(self.credenciales_cifradas)


class UberEatsWebhookEvent(models.Model):
    """
    Registro idempotente de cada webhook recibido desde Uber Eats Marketplace.
    Permite auditar, deduplicar (replay protection por event_id) y reprocesar eventos.
    """
    ESTADO_RECIBIDO = 'RECIBIDO'
    ESTADO_PROCESADO = 'PROCESADO'
    ESTADO_IGNORADO = 'IGNORADO'
    ESTADO_ERROR = 'ERROR'
    ESTADO_CHOICES = [
        (ESTADO_RECIBIDO, 'Recibido'),
        (ESTADO_PROCESADO, 'Procesado'),
        (ESTADO_IGNORADO, 'Ignorado'),
        (ESTADO_ERROR, 'Error'),
    ]

    restaurante = models.ForeignKey(
        'Restaurante',
        on_delete=models.CASCADE,
        related_name='uber_webhook_events',
        verbose_name="Restaurante"
    )
    event_id = models.CharField(
        max_length=128,
        unique=True,
        db_index=True,
        verbose_name="ID del Evento"
    )
    event_type = models.CharField(max_length=64, db_index=True, verbose_name="Tipo de Evento")
    resource_id = models.CharField(
        max_length=128,
        blank=True,
        default='',
        db_index=True,
        verbose_name="ID del Recurso"
    )
    uber_store_id = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name="Store ID Uber Eats"
    )
    payload = models.JSONField(default=dict, blank=True, verbose_name="Payload")
    estado = models.CharField(
        max_length=16,
        choices=ESTADO_CHOICES,
        default=ESTADO_RECIBIDO,
        verbose_name="Estado de procesamiento"
    )
    error_detalle = models.TextField(blank=True, default='', verbose_name="Detalle del Error")
    recibido_en = models.DateTimeField(auto_now_add=True, verbose_name="Recibido en")
    procesado_en = models.DateTimeField(null=True, blank=True, verbose_name="Procesado en")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Evento Webhook Uber Eats"
        verbose_name_plural = "Eventos Webhook Uber Eats"
        ordering = ['-recibido_en']
        indexes = [
            models.Index(fields=['restaurante', 'recibido_en'], name='uevt_rest_recib_idx'),
            models.Index(fields=['restaurante', 'resource_id'], name='uevt_rest_res_id_idx'),
        ]

    def __str__(self):
        return f"Webhook {self.event_type} ({self.event_id}) - {self.estado}"


# ==============================================================================
# FASE 2: PAGOS DESACOPLADOS, SALÓN/MESAS Y CATEGORIZACIÓN DE CATÁLOGO
# ==============================================================================

class Area(models.Model):
    """
    Área física del salón (ej. Terraza, Barra, Comedor Principal) para agrupar mesas.
    El soporte de salón es opcional por local.
    """
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='areas',
        verbose_name="Restaurante"
    )
    nombre = models.CharField(max_length=100, verbose_name="Nombre")
    activo = models.BooleanField(default=True, verbose_name="Activo")
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Área de Salón"
        verbose_name_plural = "Áreas de Salón"
        ordering = ['orden', 'nombre']

    def __str__(self):
        return f"{self.nombre} ({self.restaurante.nombre})"

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)


class Mesa(models.Model):
    """
    Mesa opcional del salón vinculada a un área. Permite servicio en salón sin
    modificar el flujo de mostrador/delivery.
    """
    ESTADO_LIBRE = 'libre'
    ESTADO_OCUPADA = 'ocupada'
    ESTADO_RESERVADA = 'reservada'
    ESTADO_CHOICES = [
        (ESTADO_LIBRE, 'Libre'),
        (ESTADO_OCUPADA, 'Ocupada'),
        (ESTADO_RESERVADA, 'Reservada'),
    ]

    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='mesas',
        verbose_name="Restaurante"
    )
    area = models.ForeignKey(
        Area,
        on_delete=models.CASCADE,
        related_name='mesas',
        verbose_name="Área"
    )
    numero = models.CharField(max_length=20, verbose_name="Número de Mesa")
    capacidad = models.IntegerField(default=4, verbose_name="Capacidad")
    activo = models.BooleanField(default=True, db_index=True, verbose_name="Activo")
    estado = models.CharField(
        max_length=20,
        choices=ESTADO_CHOICES,
        default=ESTADO_LIBRE,
        verbose_name="Estado"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Mesa"
        verbose_name_plural = "Mesas"
        ordering = ['area', 'numero']
        unique_together = ('restaurante', 'numero')

    def __str__(self):
        return f"Mesa {self.numero} ({self.restaurante.nombre})"

    def clean(self):
        super().clean()
        if self.area_id and hasattr(self, 'area') and self.area:
            if not self.restaurante_id:
                self.restaurante = self.area.restaurante
            elif self.restaurante_id != self.area.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El área '{self.area.nombre}' pertenece a "
                    f"'{self.area.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )
        elif not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()

    def save(self, *args, **kwargs):
        if self.area_id and hasattr(self, 'area') and self.area:
            if not self.restaurante_id:
                self.restaurante = self.area.restaurante
        elif not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)


class Categoria(models.Model):
    """
    Categorización opcional del catálogo de platos (ej. Entradas, Fondos, Bebestibles).
    """
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='categorias',
        verbose_name="Restaurante"
    )
    nombre = models.CharField(max_length=100, verbose_name="Nombre")
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")
    activo = models.BooleanField(default=True, verbose_name="Activo")
    grupo = models.CharField(
        max_length=40,
        choices=GRUPO_CARTA_CHOICES,
        default="Platillos",
        verbose_name="Sección en Carta"
    )

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Categoría"
        verbose_name_plural = "Categorías"
        ordering = ['orden', 'nombre']

    def __str__(self):
        return self.nombre

    def clean(self):
        super().clean()
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()

    def save(self, *args, **kwargs):
        if not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)


class Pago(models.Model):
    """
    Registro desacoplado de pagos asociados a una orden. Soporta múltiples métodos
    de pago por orden y trazabilidad por cajero y turno de caja.
    """
    restaurante = models.ForeignKey(
        Restaurante,
        on_delete=models.CASCADE,
        related_name='pagos',
        verbose_name="Restaurante"
    )
    orden = models.ForeignKey(
        Orden,
        on_delete=models.CASCADE,
        related_name='pagos',
        verbose_name="Orden"
    )
    metodo_pago = models.CharField(max_length=50, verbose_name="Método de Pago")
    monto = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Monto")
    propina = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Propina"
    )
    referencia_transaccion = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        verbose_name="Referencia de Transacción"
    )
    cajero = models.ForeignKey(
        Cajero,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pagos',
        verbose_name="Cajero"
    )
    turno = models.ForeignKey(
        TurnoCaja,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pagos',
        verbose_name="Turno de Caja"
    )
    creado_el = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de Creación")

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'
        verbose_name = "Pago"
        verbose_name_plural = "Pagos"
        ordering = ['-creado_el']
        indexes = [
            models.Index(fields=['restaurante', '-creado_el'], name='pago_rest_creado_idx'),
            models.Index(fields=['restaurante', 'orden'], name='pago_rest_orden_idx'),
        ]

    def __str__(self):
        return f"Pago #{self.id} - {self.metodo_pago} (${self.monto})"

    def clean(self):
        super().clean()
        if self.orden_id and hasattr(self, 'orden') and self.orden:
            if not self.restaurante_id:
                self.restaurante = self.orden.restaurante
            elif self.restaurante_id != self.orden.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: La orden #{self.orden.id} pertenece a "
                    f"'{self.orden.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )

        if self.cajero_id and hasattr(self, 'cajero') and self.cajero:
            if not self.restaurante_id:
                self.restaurante = self.cajero.restaurante
            elif self.restaurante_id != self.cajero.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El cajero '{self.cajero.nombre}' pertenece a "
                    f"'{self.cajero.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )

        if self.turno_id and hasattr(self, 'turno') and self.turno:
            if not self.restaurante_id:
                self.restaurante = self.turno.restaurante
            elif self.restaurante_id != self.turno.restaurante_id:
                raise ValidationError(
                    f"Contaminación cross-tenant detectada: El turno #{self.turno.id} pertenece a "
                    f"'{self.turno.restaurante.nombre}', no al restaurante '{self.restaurante.nombre}'."
                )

    def save(self, *args, **kwargs):
        if self.orden_id and hasattr(self, 'orden') and self.orden:
            if not self.restaurante_id:
                self.restaurante = self.orden.restaurante
        elif not self.restaurante_id:
            self.restaurante_id = get_default_restaurante()
        self.clean()
        super().save(*args, **kwargs)
