from django.contrib import admin
from django.utils.html import format_html
from .models import (
    Plato, Orden, Menu, OrdenItem, Insumo, RecetaItem, MovimientoStock, Restaurante, Categoria,
    IntegracionWhatsApp,
)


@admin.register(Restaurante)
class RestauranteAdmin(admin.ModelAdmin):
    """Administración de tenants y control de módulos opcionales (solo superusuario)."""

    list_display = (
        'id', 'nombre', 'slug', 'activo',
        'modulo_inventario', 'modulo_salones_mesas', 'modulo_delivery', 'modulo_cajeros'
    )
    list_editable = (
        'modulo_inventario', 'modulo_salones_mesas', 'modulo_delivery', 'modulo_cajeros'
    )
    search_fields = ('nombre', 'slug')
    list_filter = ('activo',)
    ordering = ('nombre',)
    prepopulated_fields = {'slug': ('nombre',)}
    fieldsets = (
        ('Información Básica', {
            'fields': ('nombre', 'slug', 'direccion', 'telefono', 'activo', 'api_key_delivery'),
        }),
        ('Módulos Activos (Control Desarrollador)', {
            'fields': (
                'modulo_inventario',
                'modulo_salones_mesas',
                'modulo_delivery',
                'modulo_cajeros',
            ),
            'description': (
                'Desactive un módulo para ocultar y bloquear toda su vertical en este '
                'restaurante. Los datos existentes se conservan.'
            ),
        }),
    )

    def _es_superusuario(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_module_permission(self, request):
        return self._es_superusuario(request)

    def has_view_permission(self, request, obj=None):
        return self._es_superusuario(request)

    def has_add_permission(self, request):
        return self._es_superusuario(request)

    def has_change_permission(self, request, obj=None):
        return self._es_superusuario(request)

    def has_delete_permission(self, request, obj=None):
        return self._es_superusuario(request)

# Inline de Escandallo para PlatoAdmin (F07)
class RecetaItemInline(admin.TabularInline):
    model = RecetaItem
    extra = 1
    fields = ('insumo', 'cantidad')
    autocomplete_fields = ['insumo']

# Configuración del modelo Categoria (secciones de la carta pública)
@admin.register(Categoria)
class CategoriaAdmin(admin.ModelAdmin):
    list_display = ('id', 'nombre', 'grupo', 'orden', 'activo')
    list_filter = ('grupo', 'activo')
    list_editable = ('grupo', 'orden', 'activo')
    search_fields = ('nombre',)
    ordering = ('orden', 'nombre')

# Configuración del modelo Plato con Escandallo Inline
@admin.register(Plato)
class PlatoAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'nombre', 'numero_carta', 'categoria', 'valor',
        'activo', 'visible_en_carta', 'imagen_url'
    )
    list_filter = ('activo', 'visible_en_carta', 'categoria__grupo', 'categoria')
    list_editable = ('visible_en_carta',)
    search_fields = ('nombre', 'numero_carta', 'descripcion')
    ordering = ('nombre',)
    inlines = [RecetaItemInline]

# Configuración del modelo Insumo (F06)
@admin.register(Insumo)
class InsumoAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'codigo', 'nombre', 'unidad_medida',
        'stock_actual', 'stock_minimo', 'costo_unitario',
        'activo', 'estado_stock'
    )
    list_filter = ('activo', 'unidad_medida')
    search_fields = ('codigo', 'nombre')
    ordering = ('nombre',)
    list_editable = ('stock_minimo', 'costo_unitario', 'activo')

    @admin.display(description="Estado de Stock")
    def estado_stock(self, obj):
        if obj.stock_actual <= obj.stock_minimo:
            return format_html(
                '<span style="color: white; background-color: #dc3545; padding: 3px 8px; border-radius: 4px; font-weight: bold;">Crítico / Bajo</span>'
            )
        return format_html(
            '<span style="color: white; background-color: #28a745; padding: 3px 8px; border-radius: 4px; font-weight: bold;">Normal</span>'
        )

# Configuración del modelo MovimientoStock (Kardex de Solo Lectura - F08)
@admin.register(MovimientoStock)
class MovimientoStockAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'fecha_hora', 'insumo', 'tipo',
        'cantidad', 'stock_anterior', 'stock_nuevo', 'orden'
    )
    list_filter = ('tipo', 'fecha_hora')
    search_fields = ('insumo__nombre', 'insumo__codigo', 'orden__id', 'notas')
    ordering = ('-fecha_hora',)
    readonly_fields = (
        'insumo', 'tipo', 'cantidad',
        'stock_anterior', 'stock_nuevo', 'orden',
        'fecha_hora', 'notas'
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

# Configuración del modelo Menu (Combos)
@admin.register(Menu)
class MenuAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'nombre', 'grupo', 'orden', 'precio_menus', 'precio_real', 'descuento',
        'activo', 'visible_en_carta'
    )
    list_filter = ('grupo', 'activo', 'visible_en_carta')
    list_editable = ('grupo', 'orden', 'visible_en_carta')
    search_fields = ('nombre', 'descripcion')
    ordering = ('grupo', 'orden', 'nombre')
    filter_horizontal = ('platos',)

# Configuración inline para OrdenItem
class OrdenItemInline(admin.TabularInline):
    model = OrdenItem
    extra = 1

# Configuración del modelo Orden (F09 Extended)
@admin.register(Orden)
class OrdenAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'cliente', 'fecha', 'hora', 'estado',
        'tipo_pago', 'monto_total', 'stock_descontado', 'fecha_completada'
    )
    list_filter = ('estado', 'tipo_pago', 'stock_descontado', 'fecha')
    search_fields = ('cliente', 'id')
    readonly_fields = ('fecha', 'hora', 'monto_total', 'fecha_completada', 'stock_descontado')
    inlines = [OrdenItemInline]


@admin.register(IntegracionWhatsApp)
class IntegracionWhatsAppAdmin(admin.ModelAdmin):
    """Configuración del bot de WhatsApp por restaurante (solo superusuario)."""
    list_display = ('id', 'restaurante', 'activo', 'key_id', 'actualizado_en')
    list_filter = ('activo',)
    search_fields = ('key_id', 'restaurante__nombre', 'restaurante__slug')
    readonly_fields = ('credenciales_cifradas', 'creado_en', 'actualizado_en')

    def has_add_permission(self, request):
        return False
