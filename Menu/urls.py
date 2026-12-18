"""
Menu/urls.py: Multi-Tenant Dual-Routing Architecture (Milestone M6 / Feature F32).
Provides:
1. Canonical tenant routes: /r/<slug>/pos/, /r/<slug>/kds/, /r/<slug>/inventario/
2. Centralized authentication: /login/, /logout/
3. 100% backward-compatible legacy routes without redirection: /, /pedidos/crear/, /inventario/
"""

from functools import wraps
from django.urls import path, include
from . import views
from . import views_uber_eats
from .viewsets import router as api_router

app_name = 'Menu'


def tenant_action(view_func):
    """
    Decorator / Dispatch wrapper for tenant-scoped URL patterns.
    Strips 'slug' kwarg injected by include((tenant_patterns, 'tenant'))
    so underlying views with standard signatures (request, ...) or (request, id)
    execute cleanly without raising TypeError.
    """
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        kwargs.pop("slug", None)
        return view_func(request, *args, **kwargs)
    return _wrapped


# ==============================================================================
# 1. CANONICAL MULTI-TENANT ROUTES: /r/<slug>/...
# ==============================================================================
tenant_patterns = [
    # Core Operations
    path('pos/', tenant_action(views.crear_orden), name='tenant_pos'),
    path('kds/', tenant_action(views.inicio), name='tenant_kds'),
    path('inventario/', tenant_action(views.inventario_view), name='tenant_inventario'),
    path('inventario/ajuste/', tenant_action(views.ajustar_stock_view), name='tenant_ajustar_stock'),
    path('inventario/insumo/guardar/', tenant_action(views.guardar_insumo), name='tenant_guardar_insumo'),
    path('inventario/sugerencias-ia/', tenant_action(views.sugerencias_compra_api_view), name='tenant_inventario_sugerencias_ia'),
    path('analisis/', tenant_action(views.data_analisis), name='tenant_data_analisis'),
    path('crud/', tenant_action(views.crud), name='tenant_crud'),
    path('cajeros/', tenant_action(views.cajeros_admin_view), name='tenant_cajeros_admin'),

    # Order Management & Flow
    path('pedidos/crear/', tenant_action(views.crear_orden), name='tenant_pedidos_crear'),
    path('pedidos/<int:id>/confirmar/', tenant_action(views.confirmar_orden), name='tenant_confirmar_pedido'),
    path('pedidos/<int:id>/editar/', tenant_action(views.editar_orden), name='tenant_editar_pedido'),
    path('orden/<int:id>/editar/', tenant_action(views.editar_orden), name='tenant_editar_orden'),
    path('orden/<int:id>/confirmar/', tenant_action(views.confirmar_orden), name='tenant_orden_confirmar_alias'),
    path('orden/confirmar/<int:id>/', tenant_action(views.confirmar_orden), name='tenant_confirmar_orden'),
    path('pedidos/<int:id>/eliminar/', tenant_action(views.eliminar_orden), name='tenant_eliminar_pedido'),
    path('orden/<int:id>/eliminar/', tenant_action(views.eliminar_orden), name='tenant_orden_eliminar_alias'),
    path('orden/eliminar/<int:id>/', tenant_action(views.eliminar_orden), name='tenant_eliminar_orden'),
    path('eliminar_orden/', tenant_action(views.eliminar_orden), name='tenant_eliminar_orden_action'),
    path('pedidos/<int:id>/ticket/', tenant_action(views.ticket_orden), name='tenant_ticket_orden'),
    path('orden/<int:id>/ticket/', tenant_action(views.ticket_orden), name='tenant_orden_ticket'),

    # AI Forecast REST Endpoint
    path('api/sugerencias-compra/', tenant_action(views.sugerencias_compra_api_view), name='tenant_api_sugerencias_compra'),

    # Recipes, Tiers & Entities
    path('plato/<int:plato_id>/receta/', tenant_action(views.obtener_receta_plato), name='tenant_obtener_receta_plato'),
    path('plato/<int:plato_id>/receta/guardar/', tenant_action(views.guardar_ingrediente_receta), name='tenant_guardar_ingrediente_receta'),
    path('receta/item/<int:item_id>/eliminar/', tenant_action(views.eliminar_ingrediente_receta), name='tenant_eliminar_ingrediente_receta'),
    path('plato/<int:plato_id>/price-tiers/', tenant_action(views.obtener_price_tiers_plato), name='tenant_obtener_price_tiers_plato'),
    path('plato/<int:plato_id>/price-tiers/guardar/', tenant_action(views.guardar_price_tier_plato), name='tenant_guardar_price_tier_plato'),
    path('menu/<int:menu_id>/price-tiers/', tenant_action(views.obtener_price_tiers_menu), name='tenant_obtener_price_tiers_menu'),
    path('menu/<int:menu_id>/price-tiers/guardar/', tenant_action(views.guardar_price_tier_menu), name='tenant_guardar_price_tier_menu'),
    path('plato/guardar/', tenant_action(views.guardar_plato), name='tenant_guardar_plato'),
    path('plato/eliminar/', tenant_action(views.eliminar_plato), name='tenant_eliminar_plato'),
    path('categoria/guardar/', tenant_action(views.guardar_categoria), name='tenant_guardar_categoria'),
    path('categoria/reordenar/', tenant_action(views.reordenar_categorias), name='tenant_reordenar_categorias'),
    path('categoria/eliminar/', tenant_action(views.eliminar_categoria), name='tenant_eliminar_categoria'),
    path('plato/toggle-activo/', tenant_action(views.toggle_plato_activo), name='tenant_toggle_plato_activo'),
    path('plato/toggle-carta/', tenant_action(views.toggle_plato_visible_carta), name='tenant_toggle_plato_visible_carta'),
    path('plato/subir-imagen/', tenant_action(views.subir_imagen_plato), name='tenant_subir_imagen_plato'),
    path('menu/toggle-activo/', tenant_action(views.toggle_menu_activo), name='tenant_toggle_menu_activo'),
    path('menu/subir-imagen/', tenant_action(views.subir_imagen_menu), name='tenant_subir_imagen_menu'),
    path('plato/carta-rapida/', tenant_action(views.carta_rapida_plato), name='tenant_carta_rapida_plato'),
    path('menu/carta-rapida/', tenant_action(views.carta_rapida_menu), name='tenant_carta_rapida_menu'),
    path('menu/guardar/', tenant_action(views.guardar_menu), name='tenant_guardar_menu'),
    path('menu/eliminar/', tenant_action(views.eliminar_menu), name='tenant_eliminar_menu'),
    path('menu/detalles/<int:id>/', tenant_action(views.detalles_menu), name='tenant_detalles_menu'),

    # Delivery Webhook per Tenant
    path('api/delivery/webhook/<str:plataforma>/', tenant_action(views.delivery_webhook_api), name='tenant_delivery_webhook'),

    # Uber Eats Marketplace REST API (tenant-scoped)
    path('api/uber-eats/config/', tenant_action(views_uber_eats.uber_eats_config_api), name='tenant_uber_eats_config'),
    path('api/uber-eats/store/status/', tenant_action(views_uber_eats.uber_eats_store_status_api), name='tenant_uber_eats_store_status'),
    path('api/uber-eats/orders/sync/', tenant_action(views_uber_eats.uber_eats_orders_sync_api), name='tenant_uber_eats_orders_sync'),
    path('api/uber-eats/orders/<int:orden_id>/accept/', tenant_action(views_uber_eats.uber_eats_order_accept_api), name='tenant_uber_eats_order_accept'),
    path('api/uber-eats/orders/<int:orden_id>/deny/', tenant_action(views_uber_eats.uber_eats_order_deny_api), name='tenant_uber_eats_order_deny'),
    path('api/uber-eats/orders/<int:orden_id>/ready/', tenant_action(views_uber_eats.uber_eats_order_ready_api), name='tenant_uber_eats_order_ready'),
    path('api/uber-eats/orders/<int:orden_id>/cancel/', tenant_action(views_uber_eats.uber_eats_order_cancel_api), name='tenant_uber_eats_order_cancel'),

    # Layer 1 Terminal Pairing Ceremony
    path('terminal/activar/', tenant_action(views.activar_terminal_view), name='tenant_activar_terminal'),
    path('terminal/desactivar/', tenant_action(views.desactivar_terminal_view), name='tenant_desactivar_terminal'),

    # Layer 2 Staff PIN & Shift APIs
    path('api/cajeros/disponibles/', tenant_action(views.api_cajeros_disponibles), name='tenant_api_cajeros_disponibles'),
    path('api/cajero/desbloquear/', tenant_action(views.api_cajero_desbloquear), name='tenant_api_cajero_desbloquear'),
    path('api/cajero/bloquear/', tenant_action(views.api_cajero_bloquear), name='tenant_api_cajero_bloquear'),
    path('api/cajero/estado/', tenant_action(views.api_cajero_estado), name='tenant_api_cajero_estado'),
    path('api/cajero/salir/', tenant_action(views.api_cajero_salir), name='tenant_api_cajero_salir'),
    path('api/cajero/desbloquear-supervisor/', tenant_action(views.api_supervisor_desbloquear_cajero), name='tenant_api_supervisor_desbloquear_cajero'),
    path('api/cajeros/crear/', tenant_action(views.api_cajero_crear), name='tenant_api_cajero_crear'),
    path('api/cajeros/toggle-activo/', tenant_action(views.api_cajero_toggle_activo), name='tenant_api_cajero_toggle_activo'),
    path('api/salon/guardar/', tenant_action(views.api_salon_guardar), name='tenant_api_salon_guardar'),
    path('api/salon/toggle-activo/', tenant_action(views.api_salon_toggle_activo), name='tenant_api_salon_toggle_activo'),
    path('api/mesa/guardar/', tenant_action(views.api_mesa_guardar), name='tenant_api_mesa_guardar'),
    path('api/mesa/toggle-activo/', tenant_action(views.api_mesa_toggle_activo), name='tenant_api_mesa_toggle_activo'),
    path('api/turno/abrir/', tenant_action(views.api_turno_abrir), name='tenant_api_turno_abrir'),
    path('api/turno/cerrar/', tenant_action(views.api_turno_cerrar), name='tenant_api_turno_cerrar'),
    path('api/turno/forzar-cierre/', tenant_action(views.api_turno_forzar_cierre), name='tenant_api_turno_forzar_cierre'),

    # Configuración General y Dispositivo
    path('configuracion/', tenant_action(views.configuracion_general_view), name='tenant_configuracion_general'),

    # Resumen del Día (cierre de caja, accesible por cajeros)
    path('resumen-dia/', tenant_action(views.resumen_dia), name='tenant_resumen_dia'),
    path('api/configuracion/dispositivo/', tenant_action(views.api_guardar_configuracion_dispositivo), name='tenant_api_configuracion_dispositivo'),
    path('api/configuracion/horario/', tenant_action(views.api_guardar_horario_semanal), name='tenant_api_configuracion_horario'),
    path('api/ordenes/<int:orden_id>/datos-impresion/', tenant_action(views.api_ticket_datos_impresion), name='tenant_api_ticket_datos_impresion'),
    path('ordenes/<int:orden_id>/marcar-impresa/', tenant_action(views.marcar_comanda_impresa), name='tenant_marcar_comanda_impresa'),
    path('api/whatsapp/pendientes-impresion/', tenant_action(views.api_whatsapp_pendientes_impresion), name='tenant_api_whatsapp_pendientes_impresion'),
]


# ==============================================================================
# 2. MASTER URL PATTERNS (Dual-Routing Registry)
# ==============================================================================
urlpatterns = [
    # 2.1 Autenticación de dos niveles (Restaurante y Administrador)
    path('login/', views.login_restaurante, name='login'),
    path('login_restaurante/', views.login_restaurante, name='login_restaurante'),
    path('logout_restaurante/', views.logout_restaurante, name='logout_restaurante'),
    path('login_admin/', views.login_admin, name='login_admin'),
    path('logout/', views.logout_admin, name='logout'),
    path('logout_admin/', views.logout_admin, name='logout_admin'),

    # 2.1-bis DRF API (Sección 7 AGENTS.md)
    # Tenant se resuelve vía /r/<slug>/... (Tier 1) o header X-Tenant-Slug / sesión.
    path('api/', include(api_router.urls)),
    path('r/<slug:slug>/api/', include(api_router.urls)),

    # 2.1-ter Carta Pública (sin autenticación, consumida por la web y el chatbot)
    path('api/public/menu/', views.api_public_menu, name='api_public_menu'),

    # 2.2 Canonical Tenant Root: /r/<slug>/...
    path('r/<slug:slug>/', include(tenant_patterns)),

    # 2.3 Webhooks (Slugged & Non-Slugged Fallback)
    path('api/delivery/webhook/<slug:slug>/<str:plataforma>/', views.delivery_webhook_api, name='delivery_webhook_tenant'),
    path('api/delivery/webhook/<str:plataforma>/', views.delivery_webhook_api, name='delivery_webhook_api'),

    # 2.3-bis Uber Eats Marketplace Webhook (global, tenant resuelto por store_id verificado)
    path('api/integrations/uber-eats/webhook/', views_uber_eats.uber_eats_webhook_api, name='uber_eats_webhook'),

    # 2.4 Backward-Compatible Legacy Routes (Zero-Redirect Fallback)
    path('', views.inicio, name='inicio'),
    path('cocina/', views.inicio, name='cocina'),
    path('pos/', views.crear_orden, name='pos'),
    path('pedidos/crear/', views.crear_orden, name='pedidos_crear'),
    path('orden/crear/', views.crear_orden, name='crear_orden'),
    path('pedidos/<int:id>/confirmar/', views.confirmar_orden, name='confirmar_pedido'),
    path('pedidos/<int:id>/editar/', views.editar_orden, name='editar_pedido'),
    path('orden/<int:id>/editar/', views.editar_orden, name='editar_orden'),
    path('orden/confirmar/<int:id>/', views.confirmar_orden, name='confirmar_orden'),
    path('pedidos/<int:id>/eliminar/', views.eliminar_orden, name='eliminar_pedido'),
    path('orden/eliminar/<int:id>/', views.eliminar_orden, name='eliminar_orden'),
    path('pedidos/<int:id>/ticket/', views.ticket_orden, name='ticket_orden'),
    path('orden/<int:id>/ticket/', views.ticket_orden, name='orden_ticket'),
    path('inventario/', views.inventario_view, name='inventario'),
    path('inventario/ajuste/', views.ajustar_stock_view, name='ajustar_stock'),
    path('inventario/insumo/guardar/', views.guardar_insumo, name='guardar_insumo'),
    path('api/sugerencias-compra/', views.sugerencias_compra_api_view, name='api_sugerencias_compra'),
    path('inventario/sugerencias-ia/', views.sugerencias_compra_api_view, name='inventario_sugerencias_ia'),
    path('data_analisis/', views.data_analisis, name='data_analisis'),
    path('crud/', views.crud, name='crud'),
    path('cajeros/', views.cajeros_admin_view, name='cajeros_admin'),
    path('plato/<int:plato_id>/receta/', views.obtener_receta_plato, name='obtener_receta_plato'),
    path('plato/<int:plato_id>/receta/guardar/', views.guardar_ingrediente_receta, name='guardar_ingrediente_receta'),
    path('receta/item/<int:item_id>/eliminar/', views.eliminar_ingrediente_receta, name='eliminar_ingrediente_receta'),
    path('plato/<int:plato_id>/price-tiers/', views.obtener_price_tiers_plato, name='obtener_price_tiers_plato'),
    path('plato/<int:plato_id>/price-tiers/guardar/', views.guardar_price_tier_plato, name='guardar_price_tier_plato'),
    path('menu/<int:menu_id>/price-tiers/', views.obtener_price_tiers_menu, name='obtener_price_tiers_menu'),
    path('menu/<int:menu_id>/price-tiers/guardar/', views.guardar_price_tier_menu, name='guardar_price_tier_menu'),
    path('plato/guardar/', views.guardar_plato, name='guardar_plato'),
    path('plato/eliminar/', views.eliminar_plato, name='eliminar_plato'),
    path('categoria/guardar/', views.guardar_categoria, name='guardar_categoria'),
    path('categoria/reordenar/', views.reordenar_categorias, name='reordenar_categorias'),
    path('plato/toggle-activo/', views.toggle_plato_activo, name='toggle_plato_activo'),
    path('plato/toggle-carta/', views.toggle_plato_visible_carta, name='toggle_plato_visible_carta'),
    path('plato/subir-imagen/', views.subir_imagen_plato, name='subir_imagen_plato'),
    path('menu/toggle-activo/', views.toggle_menu_activo, name='toggle_menu_activo'),
    path('menu/subir-imagen/', views.subir_imagen_menu, name='subir_imagen_menu'),
    path('plato/carta-rapida/', views.carta_rapida_plato, name='carta_rapida_plato'),
    path('menu/carta-rapida/', views.carta_rapida_menu, name='carta_rapida_menu'),
    path('categoria/eliminar/', views.eliminar_categoria, name='eliminar_categoria'),
    path('menu/guardar/', views.guardar_menu, name='guardar_menu'),
    path('menu/eliminar/', views.eliminar_menu, name='eliminar_menu'),
    path('menu/detalles/<int:id>/', views.detalles_menu, name='detalles_menu'),

    # 2.5 Layer 1 & 2 Direct / Fallback Routes
    path('terminal/activar/', views.activar_terminal_view, name='activar_terminal'),
    path('terminal/desactivar/', views.desactivar_terminal_view, name='desactivar_terminal'),
    path('api/cajeros/disponibles/', views.api_cajeros_disponibles, name='api_cajeros_disponibles'),
    path('api/cajero/desbloquear/', views.api_cajero_desbloquear, name='api_cajero_desbloquear'),
    path('api/cajero/bloquear/', views.api_cajero_bloquear, name='api_cajero_bloquear'),
    path('api/cajero/estado/', views.api_cajero_estado, name='api_cajero_estado'),
    path('api/cajero/salir/', views.api_cajero_salir, name='api_cajero_salir'),
    path('api/cajero/desbloquear-supervisor/', views.api_supervisor_desbloquear_cajero, name='api_supervisor_desbloquear_cajero'),
    path('api/cajeros/crear/', views.api_cajero_crear, name='api_cajero_crear'),
    path('api/cajeros/toggle-activo/', views.api_cajero_toggle_activo, name='api_cajero_toggle_activo'),
    path('api/salon/guardar/', views.api_salon_guardar, name='api_salon_guardar'),
    path('api/salon/toggle-activo/', views.api_salon_toggle_activo, name='api_salon_toggle_activo'),
    path('api/mesa/guardar/', views.api_mesa_guardar, name='api_mesa_guardar'),
    path('api/mesa/toggle-activo/', views.api_mesa_toggle_activo, name='api_mesa_toggle_activo'),
    path('api/turno/abrir/', views.api_turno_abrir, name='api_turno_abrir'),
    path('api/turno/cerrar/', views.api_turno_cerrar, name='api_turno_cerrar'),
    path('api/turno/forzar-cierre/', views.api_turno_forzar_cierre, name='api_turno_forzar_cierre'),

    # 2.5-bis-bis WhatsApp Bot (CHATBOT_MAINCH_V1) fail-closed order ingestion
    path('api/integrations/whatsapp/orders/', views.whatsapp_orders_api, name='whatsapp_orders_api'),

    # 2.5-bis Uber Eats Marketplace REST API (Legacy Fallbacks)
    path('api/uber-eats/config/', views_uber_eats.uber_eats_config_api, name='uber_eats_config'),
    path('api/uber-eats/store/status/', views_uber_eats.uber_eats_store_status_api, name='uber_eats_store_status'),
    path('api/uber-eats/orders/sync/', views_uber_eats.uber_eats_orders_sync_api, name='uber_eats_orders_sync'),
    path('api/uber-eats/orders/<int:orden_id>/accept/', views_uber_eats.uber_eats_order_accept_api, name='uber_eats_order_accept'),
    path('api/uber-eats/orders/<int:orden_id>/deny/', views_uber_eats.uber_eats_order_deny_api, name='uber_eats_order_deny'),
    path('api/uber-eats/orders/<int:orden_id>/ready/', views_uber_eats.uber_eats_order_ready_api, name='uber_eats_order_ready'),
    path('api/uber-eats/orders/<int:orden_id>/cancel/', views_uber_eats.uber_eats_order_cancel_api, name='uber_eats_order_cancel'),

    # Configuración General y Dispositivo (Legacy Fallbacks)
    path('configuracion/', views.configuracion_general_view, name='configuracion_general'),
    path('resumen-dia/', views.resumen_dia, name='resumen_dia'),
    path('api/configuracion/dispositivo/', views.api_guardar_configuracion_dispositivo, name='api_guardar_configuracion_dispositivo'),
    path('api/configuracion/horario/', views.api_guardar_horario_semanal, name='api_guardar_horario_semanal'),
    path('api/ordenes/<int:orden_id>/datos-impresion/', views.api_ticket_datos_impresion, name='api_ticket_datos_impresion'),
    path('ordenes/<int:orden_id>/marcar-impresa/', views.marcar_comanda_impresa, name='marcar_comanda_impresa'),
    path('api/whatsapp/pendientes-impresion/', views.api_whatsapp_pendientes_impresion, name='api_whatsapp_pendientes_impresion'),
]
