import json
from decimal import Decimal
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from unittest.mock import patch
from django.contrib.auth.models import User
from Menu.models import Plato, Menu, Orden, OrdenItem, Insumo, RecetaItem, MovimientoStock, Restaurante, PlatoPrecioCanal, Categoria
from Menu.utils import (
    imprimir_comanda,
    format_ticket_text,
    get_printer_adapter,
    BasePrinterAdapter,
    NoOpPrinterAdapter,
    WindowsSpoolerPrinterAdapter,
    EscposNetworkPrinterAdapter,
)


class HardwarePrinterDecouplingTests(TestCase):
    def setUp(self):
        self.plato = Plato.objects.create(nombre="Lomo a lo Pobre", valor=8500.0)
        self.orden = Orden.objects.create(cliente="Cliente Test", canal_venta="Local")
        self.item = OrdenItem.objects.create(orden=self.orden, plato=self.plato, cantidad=2)
        self.orden.monto_total = self.orden.calcular_total()
        self.orden.save()

    def test_imprimir_comanda_returns_contract_dict_without_exception(self):
        """Verifica que imprimir_comanda devuelve dict contractual seguro."""
        resultado = imprimir_comanda(self.orden)
        self.assertIsInstance(resultado, dict)
        self.assertIn("success", resultado)
        self.assertIn("mode", resultado)
        self.assertIn("message", resultado)
        self.assertIn(resultado["mode"], ["web_fallback", "windows_raw", "escpos_network", "noop"])

    def test_format_ticket_text_contains_order_and_item_details(self):
        """Verifica que el texto formateado contenga el ID, cliente, plato y total."""
        texto = format_ticket_text(self.orden, width=32)
        self.assertIn(f"ORDEN #{self.orden.id}", texto)
        self.assertIn("Cliente Test", texto)
        self.assertIn("Lomo a lo Pobre", texto)
        self.assertIn("17.000", texto)

    def test_combo_menu_explosion_in_ticket(self):
        """Verifica que un item de tipo Menu/Combo desglose sus platos y no diga 'Sin nombre'."""
        menu_combo = Menu.objects.create(nombre="Combo Almuerzo", precio_menus=6000.0)
        p1 = Plato.objects.create(nombre="Entrada Ensalada", valor=2000.0)
        p2 = Plato.objects.create(nombre="Plato Fondo", valor=5000.0)
        menu_combo.platos.add(p1, p2)

        orden_combo = Orden.objects.create(cliente="Cliente Combo", canal_venta="Delivery")
        OrdenItem.objects.create(orden=orden_combo, menu=menu_combo, cantidad=1)
        orden_combo.monto_total = orden_combo.calcular_total()
        orden_combo.save()

        texto = format_ticket_text(orden_combo, width=32)
        self.assertNotIn("Sin nombre", texto)
        self.assertIn("Combo Almuerzo", texto)
        self.assertIn("Entrada Ensalada", texto)

    @override_settings(PRINTER_ENABLED=True)
    def test_printer_adapter_error_handling(self):
        """Verifica captura segura de errores de impresora física."""
        with patch("Menu.utils.win32print", create=True) as mock_win:
            mock_win.OpenPrinter.side_effect = Exception("Impresora desconectada")
            resultado = imprimir_comanda(self.orden)
            self.assertIsInstance(resultado, dict)
            self.assertFalse(resultado["success"])
            self.assertEqual(resultado["mode"], "windows_raw")


class WebTicketViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.plato = Plato.objects.create(nombre="Cazuela", valor=4500.0)
        self.orden = Orden.objects.create(cliente="Juan Perez", canal_venta="Local")
        OrdenItem.objects.create(orden=self.orden, plato=self.plato, cantidad=1)
        self.orden.monto_total = self.orden.calcular_total()
        self.orden.save()

    def test_ticket_view_canonical_url(self):
        """Verifica respuesta HTTP 200 en ruta canónica /pedidos/<id>/ticket/."""
        response = self.client.get(f"/pedidos/{self.orden.id}/ticket/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"ORDEN #{self.orden.id}")
        self.assertContains(response, "Juan Perez")
        self.assertContains(response, "Cazuela")
        self.assertContains(response, "window.print()")

    def test_ticket_view_alias_url(self):
        """Verifica respuesta HTTP 200 en ruta alias /orden/<id>/ticket/."""
        response = self.client.get(f"/orden/{self.orden.id}/ticket/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"ORDEN #{self.orden.id}")

    def test_ticket_view_404_for_nonexistent_order(self):
        """Verifica 404 al solicitar un ID de orden inexistente."""
        response = self.client.get("/pedidos/999999/ticket/")
        self.assertEqual(response.status_code, 404)


class ConfirmarOrdenRemediationTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.insumo = Insumo.objects.create(
            codigo="INS-TEST-REM",
            nombre="Queso Rem",
            unidad_medida="kg",
            stock_actual=Decimal("10.000"),
            stock_minimo=Decimal("2.000"),
            costo_unitario=Decimal("5000.000")
        )
        self.plato = Plato.objects.create(nombre="Pizza Rem", valor=6000.0)
        self.receta = RecetaItem.objects.create(plato=self.plato, insumo=self.insumo, cantidad=Decimal("0.500"))

    def test_confirm_eliminated_order_returns_400(self):
        """Reject confirming an order that is in 'Eliminada' status with HTTP 400."""
        orden = Orden.objects.create(cliente="Cliente Cancelado", canal_venta="Local", estado=Orden.ESTADO_ELIMINADA)
        OrdenItem.objects.create(orden=orden, plato=self.plato, cantidad=1)

        resp = self.client.post(f"/pedidos/{orden.id}/confirmar/", data=json.dumps({}), content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data["success"])
        self.assertIn("Eliminada", data["error"])

        orden.refresh_from_db()
        self.assertEqual(orden.estado, Orden.ESTADO_ELIMINADA)
        self.assertFalse(orden.stock_descontado)
        self.insumo.refresh_from_db()
        self.assertEqual(self.insumo.stock_actual, Decimal("10.000"))

    def test_confirm_order_refreshes_stock_descontado_in_response(self):
        """Successful confirmation returns stock_descontado: True in JSON response."""
        orden = Orden.objects.create(cliente="Cliente Activo", canal_venta="Local", estado=Orden.ESTADO_EN_CURSO)
        OrdenItem.objects.create(orden=orden, plato=self.plato, cantidad=2)

        resp = self.client.post(f"/pedidos/{orden.id}/confirmar/", data=json.dumps({"tipo_pago": "Efectivo"}), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["stock_descontado"])
        self.assertEqual(data["movimientos"], 1)

        orden.refresh_from_db()
        self.assertTrue(orden.stock_descontado)
        self.assertEqual(orden.estado, Orden.ESTADO_COMPLETADA)
        self.insumo.refresh_from_db()
        self.assertEqual(self.insumo.stock_actual, Decimal("9.000"))

    def test_confirm_order_surfaces_deduction_failure(self):
        """When deduction fails, order completes but error_deduccion is logged and returned in JSON."""
        orden = Orden.objects.create(cliente="Cliente Error", canal_venta="Local", estado=Orden.ESTADO_EN_CURSO)
        OrdenItem.objects.create(orden=orden, plato=self.plato, cantidad=1)

        with patch("Menu.views.descontar_stock_orden") as mock_deduct:
            mock_deduct.return_value = {"success": False, "error": "Simulated lock timeout"}
            resp = self.client.post(f"/pedidos/{orden.id}/confirmar/", data=json.dumps({}), content_type="application/json")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertTrue(data["success"])
            self.assertFalse(data["stock_descontado"])
            self.assertEqual(data["error_deduccion"], "Simulated lock timeout")
            self.assertIn("falló la deducción", data["message"])


class ModelStringRepresentationHardeningTests(TestCase):
    def test_receta_item_str_empty_unsaved_instance(self):
        """RecetaItem.__str__ never crashes on completely empty unsaved instance."""
        r = RecetaItem()
        s = str(r)
        self.assertIn("Plato no especificado", s)
        self.assertIn("Insumo no especificado", s)

    def test_receta_item_str_partial_instance(self):
        """RecetaItem.__str__ handles partial instances with only plato or insumo."""
        p = Plato(nombre="Empanada")
        r = RecetaItem(plato=p, cantidad=Decimal("0.250"))
        s = str(r)
        self.assertIn("Empanada", s)
        self.assertIn("0.250", s)
        self.assertIn("Insumo no especificado", s)

    def test_receta_item_str_full_saved(self):
        """RecetaItem.__str__ returns standard format when fully saved."""
        p = Plato.objects.create(nombre="Completo", valor=2500)
        ins = Insumo.objects.create(codigo="INS-PALTA", nombre="Palta", unidad_medida="kg")
        r = RecetaItem.objects.create(plato=p, insumo=ins, cantidad=Decimal("0.100"))
        self.assertEqual(str(r), "Completo -> 0.100 kg de Palta")

    def test_movimiento_stock_str_empty_unsaved_instance(self):
        """MovimientoStock.__str__ never crashes on completely empty unsaved instance."""
        m = MovimientoStock()
        s = str(m)
        self.assertIn("Sin fecha", s)
        self.assertIn("#Nuevo", s)
        self.assertIn("Sin insumo", s)

    def test_movimiento_stock_str_unsaved_with_data(self):
        """MovimientoStock.__str__ formats unsaved draft with #Nuevo and provided fields."""
        ins = Insumo(codigo="INS-TOMATE", nombre="Tomate", unidad_medida="kg")
        m = MovimientoStock(insumo=ins, tipo="AJUSTE_MANUAL", cantidad=Decimal("1.500"))
        s = str(m)
        self.assertIn("Sin fecha", s)
        self.assertIn("#Nuevo", s)
        self.assertIn("AJUSTE_MANUAL", s)
        self.assertIn("Tomate (1.500 kg)", s)

    def test_movimiento_stock_str_saved_instance(self):
        """MovimientoStock.__str__ formats saved instance with timestamp and #<id>."""
        ins = Insumo.objects.create(codigo="INS-CEBOLLA", nombre="Cebolla", unidad_medida="kg")
        m = MovimientoStock.objects.create(
            insumo=ins,
            tipo="CONSUMO_ORDEN",
            cantidad=Decimal("0.300"),
            stock_anterior=Decimal("5.000"),
            stock_nuevo=Decimal("4.700")
        )
        s = str(m)
        self.assertIn(f"#{m.id}", s)
        self.assertIn("CONSUMO_ORDEN", s)
        self.assertIn("Cebolla (0.300 kg)", s)
        self.assertNotIn("Sin fecha", s)



from django.utils import timezone
from pydantic import ValidationError
from Menu.services.inventory_service import descontar_stock_orden
from src.ai_forecast.schemas import (
    InsumoSugerido,
    SugerenciaOrdenCompra,
    parse_and_validate_forecast_json,
)
from src.ai_forecast.fallback import calcular_reorden_heuristico
from src.ai_forecast.forecaster import (
    calcular_consumo_diario_insumos,
    generar_sugerencias_compra,
)


class OrderLifecycleAndEscandalloIntegrationTests(TestCase):
    """
    Feature F25 — Pruebas de integración del ciclo de vida de órdenes,
    escandallo (recetas), deducción atómica de inventario y trazabilidad Kardex.
    """

    def setUp(self):
        self.client = Client()
        # Insumos
        self.insumo_carne = Insumo.objects.create(
            codigo="INS-CARNE",
            nombre="Carne Vacuno",
            unidad_medida="kg",
            stock_actual=Decimal("20.000"),
            stock_minimo=Decimal("5.000"),
            costo_unitario=Decimal("8000.000"),
        )
        self.insumo_queso = Insumo.objects.create(
            codigo="INS-QUESO",
            nombre="Queso Chanco",
            unidad_medida="kg",
            stock_actual=Decimal("10.000"),
            stock_minimo=Decimal("3.000"),
            costo_unitario=Decimal("6000.000"),
        )
        self.insumo_pan = Insumo.objects.create(
            codigo="INS-PAN",
            nombre="Pan Frica",
            unidad_medida="un",
            stock_actual=Decimal("50.000"),
            stock_minimo=Decimal("15.000"),
            costo_unitario=Decimal("350.000"),
        )

        # Platos
        self.plato_burger = Plato.objects.create(nombre="Hamburguesa con Queso", valor=5500.0)
        RecetaItem.objects.create(plato=self.plato_burger, insumo=self.insumo_carne, cantidad=Decimal("0.200"))
        RecetaItem.objects.create(plato=self.plato_burger, insumo=self.insumo_queso, cantidad=Decimal("0.080"))
        RecetaItem.objects.create(plato=self.plato_burger, insumo=self.insumo_pan, cantidad=Decimal("1.000"))

        self.plato_papas = Plato.objects.create(nombre="Porción Papas", valor=2500.0)

        # Combo
        self.combo = Menu.objects.create(nombre="Promo Burger Completa", precio_menus=7000.0)
        self.combo.platos.add(self.plato_burger, self.plato_papas)

    def test_order_creation_items_and_total_calculation(self):
        """Verifica la creación de orden con platos y combos y el cálculo correcto de montos."""
        orden = Orden.objects.create(cliente="Carlos Test", canal_venta="Local")
        OrdenItem.objects.create(orden=orden, plato=self.plato_burger, cantidad=2)
        OrdenItem.objects.create(orden=orden, menu=self.combo, cantidad=1)

        total = orden.calcular_total()
        # 2 * 5500 + 1 * 7000 = 18000
        self.assertEqual(total, 18000.0)
        orden.monto_total = total
        orden.save()
        self.assertEqual(orden.items.count(), 2)

    def test_order_state_transitions_en_curso_to_completada(self):
        """Verifica transiciones de estado de la orden y registro de fecha_completada."""
        orden = Orden.objects.create(cliente="Ana Test", canal_venta="PedidosYa", estado=Orden.ESTADO_EN_CURSO)
        OrdenItem.objects.create(orden=orden, plato=self.plato_burger, cantidad=1)

        orden.estado = Orden.ESTADO_COMPLETADA
        orden.fecha_completada = timezone.now()
        orden.save()

        orden.refresh_from_db()
        self.assertEqual(orden.estado, Orden.ESTADO_COMPLETADA)
        self.assertIsNotNone(orden.fecha_completada)

    def test_atomic_stock_deduction_and_kardex_logging(self):
        """Verifica descuento atómico de inventario por recetas y creación de auditoría Kardex."""
        orden = Orden.objects.create(cliente="Test Kardex", canal_venta="Local", estado=Orden.ESTADO_EN_CURSO)
        OrdenItem.objects.create(orden=orden, plato=self.plato_burger, cantidad=3)

        res = descontar_stock_orden(orden.id)
        self.assertTrue(res["success"])
        self.assertEqual(res["movimientos"], 3)

        self.insumo_carne.refresh_from_db()
        self.insumo_queso.refresh_from_db()
        self.insumo_pan.refresh_from_db()

        # 3 hamburguesas -> 3 * 0.200 = 0.600 carne (20.000 - 0.600 = 19.400)
        self.assertEqual(self.insumo_carne.stock_actual, Decimal("19.400"))
        # 3 * 0.080 = 0.240 queso (10.000 - 0.240 = 9.760)
        self.assertEqual(self.insumo_queso.stock_actual, Decimal("9.760"))
        # 3 * 1 = 3 pan (50.000 - 3.000 = 47.000)
        self.assertEqual(self.insumo_pan.stock_actual, Decimal("47.000"))

        movs = MovimientoStock.objects.filter(orden=orden)
        self.assertEqual(movs.count(), 3)
        for m in movs:
            self.assertEqual(m.tipo, "CONSUMO_ORDEN")
            self.assertGreater(m.cantidad, 0)

    def test_combo_menu_recipe_explosion_stock_deduction(self):
        """Verifica que un combo explote sus platos y descuente los insumos correspondientes."""
        orden = Orden.objects.create(cliente="Test Combo Explosion", canal_venta="Delivery")
        OrdenItem.objects.create(orden=orden, menu=self.combo, cantidad=2)

        res = descontar_stock_orden(orden.id)
        self.assertTrue(res["success"])

        self.insumo_carne.refresh_from_db()
        # 2 combos * 1 burger cada uno * 0.200 carne = 0.400 (20.000 - 0.400 = 19.600)
        self.assertEqual(self.insumo_carne.stock_actual, Decimal("19.600"))

    def test_stock_deduction_idempotency_prevents_double_decrement(self):
        """Verifica que invocar el servicio de deducción dos veces sobre la misma orden sea idempotente."""
        orden = Orden.objects.create(cliente="Test Idempotente", canal_venta="Local")
        OrdenItem.objects.create(orden=orden, plato=self.plato_burger, cantidad=1)

        res1 = descontar_stock_orden(orden.id)
        self.assertTrue(res1["success"])

        self.insumo_carne.refresh_from_db()
        stock_tras_primera = self.insumo_carne.stock_actual

        res2 = descontar_stock_orden(orden.id)
        self.assertTrue(res2["success"])
        self.assertTrue(res2.get("idempotente", False) or res2["movimientos"] == 0)

        self.insumo_carne.refresh_from_db()
        self.assertEqual(self.insumo_carne.stock_actual, stock_tras_primera)

    def test_low_stock_alert_generation(self):
        """Verifica que al caer el stock por debajo del mínimo se retornen alertas de stock crítico."""
        # Dejar carne en stock mínimo o cercano
        self.insumo_carne.stock_actual = Decimal("5.100")
        self.insumo_carne.save()

        orden = Orden.objects.create(cliente="Test Alerta", canal_venta="Local")
        # 1 burger consume 0.200 carne -> stock final 4.900 < stock_minimo 5.000
        OrdenItem.objects.create(orden=orden, plato=self.plato_burger, cantidad=1)

        res = descontar_stock_orden(orden.id)
        self.assertTrue(res["success"])
        alertas = res.get("alertas_stock_minimo", [])
        self.assertGreaterEqual(len(alertas), 1)
        codigos_alerta = [a.get("codigo") or a.get("insumo") for a in alertas]
        self.assertTrue(any("INS-CARNE" in str(c) for c in codigos_alerta))


class AIForecastingAndGuardrailsTests(TestCase):
    """
    Feature F25 — Pruebas de integración y unitarias para esquemas Pydantic,
    guardrails de IA, fallback determinístico ROP y endpoints de sugerencia de compras.
    """

    def setUp(self):
        self.client = Client()
        self.insumo1 = Insumo.objects.create(
            codigo="INS-TOMATE",
            nombre="Tomate Fresco",
            unidad_medida="kg",
            stock_actual=Decimal("5.000"),
            stock_minimo=Decimal("10.000"),
            costo_unitario=Decimal("1200.000"),
            activo=True,
        )
        self.insumo2 = Insumo.objects.create(
            codigo="INS-CEBOLLA",
            nombre="Cebolla Blanca",
            unidad_medida="kg",
            stock_actual=Decimal("15.000"),
            stock_minimo=Decimal("8.000"),
            costo_unitario=Decimal("900.000"),
            activo=True,
        )

    def test_insumo_sugerido_schema_validations(self):
        """Verifica validaciones de InsumoSugerido: strings no vacíos y subtotal coherente."""
        item = InsumoSugerido(
            insumo_id=1,
            codigo="  INS-TEST  ",
            nombre="  Insumo Test  ",
            unidad_medida="kg",
            stock_actual=2.0,
            stock_minimo=5.0,
            consumo_diario_estimado=1.5,
            cantidad_sugerida=6.0,
            costo_unitario=1000.0,
            costo_subtotal=6000.0,
            justificacion="  Reabastecimiento regular  ",
        )
        self.assertEqual(item.codigo, "INS-TEST")
        self.assertEqual(item.nombre, "Insumo Test")
        self.assertEqual(item.justificacion, "Reabastecimiento regular")
        self.assertEqual(item.costo_subtotal, 6000.0)

    def test_insumo_sugerido_rejects_empty_strings(self):
        """Verifica rechazo de strings vacíos en InsumoSugerido."""
        with self.assertRaises(ValidationError):
            InsumoSugerido(
                insumo_id=1,
                codigo="   ",
                nombre="Valido",
                unidad_medida="kg",
                stock_actual=1.0,
                stock_minimo=1.0,
                consumo_diario_estimado=1.0,
                cantidad_sugerida=1.0,
                costo_unitario=100.0,
                costo_subtotal=100.0,
                justificacion="Valido",
            )

    def test_sugerencia_orden_compra_budget_reconciliation(self):
        """Verifica que SugerenciaOrdenCompra auto-reconcilie el presupuesto total con la suma de líneas."""
        item = InsumoSugerido(
            insumo_id=1,
            codigo="INS-1",
            nombre="Insumo 1",
            unidad_medida="kg",
            stock_actual=0.0,
            stock_minimo=5.0,
            consumo_diario_estimado=1.0,
            cantidad_sugerida=5.0,
            costo_unitario=2000.0,
            costo_subtotal=10000.0,
            justificacion="Stockout",
        )
        # Pasamos un presupuesto erróneo (0.0) que debe reconciliarse a 10000.0
        po = SugerenciaOrdenCompra(
            items_sugeridos=[item],
            presupuesto_estimado_total=0.0,
            periodo_dias=7,
        )
        self.assertEqual(po.presupuesto_estimado_total, 10000.0)

    def test_parse_and_validate_forecast_json_cleaning(self):
        """Verifica el saneamiento de markdown codeblocks en parse_and_validate_forecast_json."""
        raw_json = """```json
        {
            "items_sugeridos": [
                {
                    "insumo_id": 1,
                    "codigo": "INS-MOCK",
                    "nombre": "Insumo Mock",
                    "unidad_medida": "kg",
                    "stock_actual": 1.0,
                    "stock_minimo": 4.0,
                    "consumo_diario_estimado": 1.0,
                    "cantidad_sugerida": 5.0,
                    "costo_unitario": 1500.0,
                    "costo_subtotal": 7500.0,
                    "justificacion": "Demanda pronosticada"
                }
            ],
            "presupuesto_estimado_total": 7500.0,
            "periodo_dias": 7,
            "metodo": "LLM_GENERATED"
        }
        ```"""
        resultado = parse_and_validate_forecast_json(raw_json)
        self.assertIsInstance(resultado, SugerenciaOrdenCompra)
        self.assertEqual(len(resultado.items_sugeridos), 1)
        self.assertEqual(resultado.items_sugeridos[0].codigo, "INS-MOCK")

    def test_parse_and_validate_forecast_json_rejection_invalid(self):
        """Verifica que JSON inválido o vacío lance excepción."""
        with self.assertRaises(ValueError):
            parse_and_validate_forecast_json("")

        with self.assertRaises(Exception):
            parse_and_validate_forecast_json("Este no es un json valido")

    def test_deterministic_fallback_reorder_point_calculation(self):
        """Verifica el cálculo exacto de Punto de Reorden en calcular_reorden_heuristico."""
        # Tomate: StockActual 5, StockMin 10, ConsumoDiario 3.0, LeadTime 2
        # Demanda LeadTime = 3.0 * 2 = 6.0
        # ROP = 6.0 + 10.0 = 16.0
        # Deficit = 16.0 - 5.0 = 11.0 kg sugerido
        consumos = {self.insumo1.id: 3.0, self.insumo2.id: 1.0}
        resultado = calcular_reorden_heuristico(
            insumos=[self.insumo1, self.insumo2],
            consumos_diarios=consumos,
            dias_lead_time=2,
            dias_proyeccion=7,
        )
        self.assertEqual(resultado.metodo, "HEURISTIC_FALLBACK")
        items = {it.codigo: it for it in resultado.items_sugeridos}
        self.assertEqual(items["INS-TOMATE"].cantidad_sugerida, 11.0)
        # Cebolla: StockActual 15, StockMin 8, Consumo 1 * 2 = 2. ROP = 10 <= 15 -> 0.0
        self.assertEqual(items["INS-CEBOLLA"].cantidad_sugerida, 0.0)

    def test_calcular_consumo_diario_insumos_from_orders(self):
        """Verifica la agregación de ventas históricas a consumo diario de insumos."""
        plato = Plato.objects.create(nombre="Ensalada Tomate", valor=3000)
        RecetaItem.objects.create(plato=plato, insumo=self.insumo1, cantidad=Decimal("0.500"))

        orden = Orden.objects.create(
            cliente="Cliente Ensalada",
            canal_venta="Local",
            estado=Orden.ESTADO_COMPLETADA,
            fecha=timezone.now().date(),
        )
        OrdenItem.objects.create(orden=orden, plato=plato, cantidad=4)

        consumos = calcular_consumo_diario_insumos(dias_historia=7)
        # 4 platos * 0.500 = 2.0 kg consumidos en 1 día activo = 2.0 kg/día
        self.assertIn(self.insumo1.id, consumos)
        self.assertEqual(consumos[self.insumo1.id], 2.0)

    def test_ai_suggestions_api_endpoints_get_and_options(self):
        """Verifica que los endpoints /api/sugerencias-compra/ y /inventario/sugerencias-ia/ respondan HTTP 200."""
        # GET sugerencias
        resp = self.client.get("/api/sugerencias-compra/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("items_sugeridos", data)
        self.assertIn("presupuesto_estimado_total", data)

        # OPTIONS
        resp_opt = self.client.options("/api/sugerencias-compra/")
        self.assertEqual(resp_opt.status_code, 200)
        self.assertIn("GET", resp_opt.headers.get("Allow", ""))

        # POST no permitido -> 405
        resp_post = self.client.post("/api/sugerencias-compra/", data={})
        self.assertEqual(resp_post.status_code, 405)


from django.contrib.auth.models import User

class AdminRoleAndRecipeAnalyticsTests(TestCase):
    """
    Tests de seguridad RBAC para separar Admin vs Cajero, 
    editor de escandallo/recetas y cálculo de métricas financieras (Ticket Promedio).
    """

    def setUp(self):
        self.client = Client()
        # Admin / Dueño
        self.admin_user = User.objects.create_superuser(username="admin_test", password="password123", email="admin@test.cl")
        # Cajero (sin staff)
        self.cajero_user = User.objects.create_user(username="cajero_test", password="password123")

        self.insumo_tomate = Insumo.objects.create(
            codigo="INS-TOM-01",
            nombre="Tomate Granel",
            unidad_medida="kg",
            stock_actual=Decimal("10.000"),
            stock_minimo=Decimal("2.000"),
            costo_unitario=Decimal("1200.000")
        )
        self.plato = Plato.objects.create(nombre="Ensalada Chilena", valor=4500.0)

    def test_cajero_blocked_from_admin_views(self):
        """
        El perfil de caja no puede entrar a /inventario/ ni /data_analisis/.

        /crud/ ya no es exclusivo de admin: en Modo Caja es el tablero de la
        edición diaria de carta, por lo que sin sesión de restaurante redirige
        al login de restaurante (/login_restaurante/). Inventario y Data Análisis
        siguen protegidos por `admin_required` y redirigen a /login_admin/.
        """
        # Usuario no autenticado: /crud/ exige sesión de restaurante (Nivel 1)
        resp_crud = self.client.get("/crud/")
        self.assertEqual(resp_crud.status_code, 302)
        self.assertIn("/login_restaurante/", resp_crud.url)

        resp_inv = self.client.get("/inventario/")
        self.assertEqual(resp_inv.status_code, 302)

        resp_analisis = self.client.get("/data_analisis/")
        self.assertEqual(resp_analisis.status_code, 302)

        # Cajero logueado pero sin privilegios staff
        self.client.login(username="cajero_test", password="password123")
        resp_cajero = self.client.get("/crud/")
        self.assertEqual(resp_cajero.status_code, 302)

    def test_admin_has_full_access(self):
        """El administrador tiene acceso completo a CRUD, Inventario y Data Análisis."""
        self.client.login(username="admin_test", password="password123")

        resp_crud = self.client.get("/crud/")
        self.assertEqual(resp_crud.status_code, 200)

        resp_inv = self.client.get("/inventario/")
        self.assertEqual(resp_inv.status_code, 200)

        resp_analisis = self.client.get("/data_analisis/")
        self.assertEqual(resp_analisis.status_code, 200)
        self.assertContains(resp_analisis, "Ticket Promedio")

    def test_receta_escandallo_api_lifecycle(self):
        """Verifica la asignación, consulta y eliminación de ingredientes en la receta de un plato."""
        self.client.login(username="admin_test", password="password123")

        # 1. Agregar ingrediente a la receta
        resp_add = self.client.post(
            f"/plato/{self.plato.id}/receta/guardar/",
            data=json.dumps({"insumo_id": self.insumo_tomate.id, "cantidad": "0.350"}),
            content_type="application/json"
        )
        self.assertEqual(resp_add.status_code, 200)
        self.assertTrue(resp_add.json()["success"])

        # 2. Consultar receta
        resp_get = self.client.get(f"/plato/{self.plato.id}/receta/")
        self.assertEqual(resp_get.status_code, 200)
        data = resp_get.json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["insumo_codigo"], "INS-TOM-01")
        self.assertEqual(data["items"][0]["cantidad"], 0.35)
        # Costo: 0.35 * 1200 = 420
        self.assertEqual(data["plato"]["costo_total"], 420.0)

        # 3. Eliminar ingrediente de la receta
        item_id = data["items"][0]["id"]
        resp_del = self.client.post(f"/receta/item/{item_id}/eliminar/")
        self.assertEqual(resp_del.status_code, 200)
        self.assertEqual(RecetaItem.objects.filter(plato=self.plato).count(), 0)

    def test_data_analisis_ticket_promedio_calculation(self):
        """Verifica el cálculo de Ticket Promedio con órdenes completadas."""
        self.client.login(username="admin_test", password="password123")

        # Crear 2 órdenes completadas: 1x4500 ($4500) y 3x4500 ($13500) -> Total $18000 -> Ticket Promedio $9000
        o1 = Orden.objects.create(cliente="Cli 1", canal_venta="Local", estado=Orden.ESTADO_COMPLETADA)
        OrdenItem.objects.create(orden=o1, plato=self.plato, cantidad=1)
        o1.save()

        o2 = Orden.objects.create(cliente="Cli 2", canal_venta="Delivery", estado=Orden.ESTADO_COMPLETADA)
        OrdenItem.objects.create(orden=o2, plato=self.plato, cantidad=3)
        o2.save()

        # Orden eliminada/cancelada: no debe afectar las métricas de venta real
        o3 = Orden.objects.create(cliente="Cli Cancelado", canal_venta="Local", estado=Orden.ESTADO_ELIMINADA)
        OrdenItem.objects.create(orden=o3, plato=self.plato, cantidad=10)
        o3.save()

        resp = self.client.get("/data_analisis/")
        self.assertEqual(resp.status_code, 200)
        # Contexto contiene ticket_promedio = 9000.0 (18000 / 2)
        self.assertEqual(resp.context["total_facturado"], 18000.0)
        self.assertEqual(resp.context["total_ordenes_completadas"], 2)
        self.assertEqual(resp.context["ticket_promedio"], 9000.0)


class MultiTenancyAndDeliveryIntegrationTests(TestCase):
    def setUp(self):
        self.client = Client()
        # Inquilino base Mainch
        self.restaurante_mainch, _ = Restaurante.objects.get_or_create(
            slug="mainch",
            defaults={"nombre": "Mainch", "direccion": "Valparaíso"}
        )
        self.admin_user, _ = User.objects.get_or_create(
            username="Mainch",
            defaults={"is_staff": True, "is_superuser": True}
        )
        self.admin_user.set_password("Mainch1valpo")
        self.admin_user.save()

        # Sesión de restaurante (Nivel 1) requerida por las vistas operativas.
        session = self.client.session
        session["restaurante_id"] = self.restaurante_mainch.id
        session["active_tenant_slug"] = self.restaurante_mainch.slug
        session.save()

        # Plato con precio salón $5.000
        self.plato = Plato.objects.create(
            restaurante=self.restaurante_mainch,
            nombre="Sushi Roll Acevichado",
            valor=5000.0
        )
        # Price Tiers diferenciados por canal
        self.tier_ubereats = PlatoPrecioCanal.objects.create(
            plato=self.plato,
            canal=Orden.CANAL_UBER_EATS,
            sku_externo="UBER-SUSHI-ACEV",
            precio=6500.0
        )
        self.tier_pedidosya = PlatoPrecioCanal.objects.create(
            plato=self.plato,
            canal=Orden.CANAL_PEDIDOS_YA,
            sku_externo="PEYA-SUSHI-ACEV",
            precio=6200.0
        )

    def test_price_tier_resolution(self):
        """Verifica que el plato entregue su precio diferenciado por canal."""
        self.assertEqual(self.plato.get_precio_para_canal("Local"), 5000.0)
        self.assertEqual(self.plato.get_precio_para_canal("UberEats"), 6500.0)
        self.assertEqual(self.plato.get_precio_para_canal("PedidosYa"), 6200.0)
        # Canal no configurado recurre al precio base de la carta
        self.assertEqual(self.plato.get_precio_para_canal("Whatsapp"), 5000.0)

    def test_delivery_webhook_ubereats_successful_ingestion(self):
        """Verifica que el webhook de Uber Eats procese la orden con su precio diferenciado y SKU externo."""
        payload = {
            "order_id": "UBER-ORD-9988",
            "cliente": "Camila Silva",
            "detalles_entrega": {
                "direccion": "Calle Prat 123, Depto 402",
                "telefono": "+56 9 8888 7777",
                "repartidor": "Rodrigo (Moto)"
            },
            "items": [
                {
                    "sku": "UBER-SUSHI-ACEV",
                    "cantidad": 2,
                    "notas": "Sin jengibre"
                }
            ]
        }
        resp = self.client.post(
            "/api/delivery/webhook/ubereats/",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_DELIVERY_API_KEY=self.restaurante_mainch.api_key_delivery
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertTrue(data["success"])
        orden_id = data["orden_id"]

        orden = Orden.objects.get(id=orden_id)
        self.assertEqual(orden.canal_venta, "UberEats")
        self.assertEqual(orden.order_id_externo, "UBER-ORD-9988")
        self.assertEqual(orden.cliente, "Camila Silva (UberEats)")
        self.assertTrue(orden.es_delivery)
        # Subtotal: 2 * 6500 = 13000
        self.assertEqual(orden.monto_total, 13000.0)
        self.assertEqual(orden.items.count(), 1)
        item = orden.items.first()
        self.assertEqual(item.precio_unitario, 6500.0)
        self.assertEqual(item.subtotal, 13000.0)

    def test_delivery_webhook_idempotency(self):
        """Verifica que reenviar el mismo order_id externo no duplique la orden."""
        payload = {
            "order_id": "UBER-DUP-1122",
            "cliente": "Pedro Dup",
            "items": [{"sku": "UBER-SUSHI-ACEV", "cantidad": 1}]
        }
        resp1 = self.client.post(
            "/api/delivery/webhook/ubereats/",
            data=json.dumps(payload),
            content_type="application/json"
        )
        self.assertEqual(resp1.status_code, 201)

        # Segundo envío idéntico
        resp2 = self.client.post(
            "/api/delivery/webhook/ubereats/",
            data=json.dumps(payload),
            content_type="application/json"
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["repetido"])
        self.assertEqual(Orden.objects.filter(order_id_externo="UBER-DUP-1122").count(), 1)

    def test_pos_channel_restriction_cashier_blocked_from_delivery(self):
        """Un cajero sin turno abierto no puede cerrar pedidos manuales (exige turno)."""
        # Intento de cajero sin turno de caja abierto.
        resp = self.client.post(
            "/pedidos/crear/",
            data=json.dumps({
                "cliente": "Intento Cajero",
                "canal": "UberEats",
                "tipo_pago": "Efectivo",
                "items": [{"id": self.plato.id, "tipo": "plato", "cantidad": 1}]
            }),
            content_type="application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()["success"])
        self.assertIn("turno", resp.json()["message"].lower())
        self.assertFalse(
            Orden.objects.filter(cliente="Intento Cajero").exists()
        )

        # Mismo intento con Admin autenticado: permitido
        self.client.login(username="Mainch", password="Mainch1valpo")
        resp_admin = self.client.post(
            "/pedidos/crear/",
            data=json.dumps({
                "cliente": "Admin Delivery Manual",
                "canal": "UberEats",
                "tipo_pago": "Efectivo",
                "items": [{"id": self.plato.id, "tipo": "plato", "cantidad": 1}]
            }),
            content_type="application/json"
        )
        self.assertEqual(resp_admin.status_code, 201)
        self.assertTrue(resp_admin.json()["success"])

    def test_kds_segmentation_local_vs_delivery(self):
        """Verifica que la vista KDS segmente correctamente pedidos locales vs delivery."""
        o_local = Orden.objects.create(
            restaurante=self.restaurante_mainch,
            cliente="Mesa 4",
            canal_venta="Local",
            estado=Orden.ESTADO_EN_CURSO
        )
        o_delivery = Orden.objects.create(
            restaurante=self.restaurante_mainch,
            cliente="Juan Delivery",
            canal_venta="PedidosYa",
            order_id_externo="PEYA-777",
            estado=Orden.ESTADO_EN_CURSO
        )

        resp = self.client.get(
            "/",
            HTTP_HX_REQUEST="true"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pedidos_local", resp.context)
        self.assertIn("pedidos_delivery", resp.context)
        self.assertIn(o_local, resp.context["pedidos_local"])
        self.assertIn(o_delivery, resp.context["pedidos_delivery"])

    def test_delivery_analytics_evolution(self):
        """Verifica que la vista Data Análisis calcule métricas del canal delivery."""
        self.client.login(username="Mainch", password="Mainch1valpo")

        # Local completada: $5000
        o_local = Orden.objects.create(
            restaurante=self.restaurante_mainch,
            cliente="Local 1",
            canal_venta="Local",
            estado=Orden.ESTADO_COMPLETADA
        )
        OrdenItem.objects.create(orden=o_local, plato=self.plato, cantidad=1, precio_unitario=5000.0)
        o_local.save()

        # Uber Eats completada: $13000
        o_uber = Orden.objects.create(
            restaurante=self.restaurante_mainch,
            cliente="Uber 1",
            canal_venta="UberEats",
            estado=Orden.ESTADO_COMPLETADA
        )
        OrdenItem.objects.create(orden=o_uber, plato=self.plato, cantidad=2, precio_unitario=6500.0)
        o_uber.save()

        resp = self.client.get("/data_analisis/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_delivery_facturado"], 13000.0)
        self.assertEqual(resp.context["total_ubereats"], 13000.0)
        self.assertEqual(resp.context["total_peya"], 0.0)
        self.assertEqual(resp.context["ticket_promedio_delivery"], 13000.0)
        self.assertEqual(resp.context["ticket_promedio_local"], 5000.0)





class PosCatalogPhase2UiTests(TestCase):
    """POS 3/4-1/4: agrupación por categoría, tarjetas compactas y orden editable."""

    def setUp(self):
        self.client = Client()
        self.tenant = Restaurante.objects.create(
            nombre="POS Fase 2", slug="pos-fase-2"
        )
        self.otro = Restaurante.objects.create(
            nombre="POS Fase 2 Otro", slug="pos-fase-2-otro"
        )
        self.admin = User.objects.create_superuser(
            username="pos_fase2_admin", password="password123", email="pos2@test.cl"
        )
        self.client.login(username="pos_fase2_admin", password="password123")
        self._activar_tenant(self.client, self.tenant)

    def _activar_tenant(self, cliente, tenant):
        session = cliente.session
        session["restaurante_id"] = tenant.id
        session["active_tenant_slug"] = tenant.slug
        session.save()

    def _pos_url(self, tenant=None):
        tenant = tenant or self.tenant
        return f"/r/{tenant.slug}/pos/"

    def test_pos_agrupa_por_categoria_y_ordena_numero_carta_natural(self):
        cat_fondos = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatFondos", orden=1
        )
        cat_entradas = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatEntradas", orden=2
        )
        Plato.objects.create(
            restaurante=self.tenant,
            nombre="Plato Entrada",
            valor=Decimal("1000.00"),
            categoria=cat_entradas,
            numero_carta="0",
        )

        codigos = ["1", "2", "3.1", "3.2", "3.3", "3.4", "3.10", "9", "10.1", "10.4", ""]
        for code in codigos:
            Plato.objects.create(
                restaurante=self.tenant,
                nombre=f"Plato {code}" if code else "Plato Zeta",
                valor=Decimal("1500.00"),
                categoria=cat_fondos,
                numero_carta=code,
            )
        Plato.objects.create(
            restaurante=self.tenant,
            nombre="Plato Archivado Oculto",
            valor=Decimal("9999.00"),
            categoria=cat_fondos,
            numero_carta="99",
            activo=False,
        )

        resp = self.client.get(self._pos_url())
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # Categoria.orden manda: CatFondos (1) antes que CatEntradas (2).
        self.assertLess(html.find("CatFondos"), html.find("CatEntradas"))

        nombres_esperados = [f"Plato {c}" for c in codigos if c] + ["Plato Zeta"]
        posiciones = [html.find(nombre) for nombre in nombres_esperados]
        self.assertTrue(all(pos >= 0 for pos in posiciones), posiciones)
        self.assertEqual(posiciones, sorted(posiciones), "Orden natural de N° de carta incorrecto")
        self.assertNotIn("Plato Archivado Oculto", html)

    def test_pos_renderiza_descripcion_layout_y_control_solo_admin(self):
        cat = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatDetalle", orden=0
        )
        Plato.objects.create(
            restaurante=self.tenant,
            nombre="Plato Detalle",
            valor=Decimal("4500.00"),
            categoria=cat,
            numero_carta="3.1",
            descripcion="Queso derretido y tomate",
        )

        resp = self.client.get(self._pos_url())
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'class="pos-grid"')
        self.assertContains(resp, '<details class="dish-desc')
        self.assertContains(resp, "Queso derretido y tomate")
        self.assertContains(resp, f'data-category-id="{cat.id}"')
        self.assertContains(resp, 'data-numero="3.1"')
        self.assertContains(resp, 'id="btn-ordenar-categorias"')
        self.assertContains(resp, 'id="tabs-categorias"')

        cajero_user = User.objects.create_user(
            username="pos_fase2_cajero", password="password123"
        )
        cliente_cajero = Client()
        cliente_cajero.login(username=cajero_user.username, password="password123")
        self._activar_tenant(cliente_cajero, self.tenant)

        resp_cajero = cliente_cajero.get(self._pos_url())
        self.assertEqual(resp_cajero.status_code, 200)
        self.assertNotContains(resp_cajero, 'id="btn-ordenar-categorias"')

    def test_reordenar_categorias_admin_actualiza_pos_y_aisla_tenant(self):
        cat_uno = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatUno", orden=0
        )
        cat_dos = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatDos", orden=1
        )
        Plato.objects.create(
            restaurante=self.tenant, nombre="Plato Uno", valor=Decimal("1000.00"),
            categoria=cat_uno, numero_carta="1",
        )
        Plato.objects.create(
            restaurante=self.tenant, nombre="Plato Dos", valor=Decimal("2000.00"),
            categoria=cat_dos, numero_carta="2",
        )

        url = f"/r/{self.tenant.slug}/categoria/reordenar/"
        resp = self.client.post(
            url,
            data=json.dumps({"orden_ids": [cat_dos.id, cat_uno.id]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])

        cat_uno.refresh_from_db()
        cat_dos.refresh_from_db()
        self.assertEqual(cat_dos.orden, 0)
        self.assertEqual(cat_uno.orden, 1)

        html = self.client.get(self._pos_url()).content.decode("utf-8")
        self.assertLess(html.find("CatDos"), html.find("CatUno"))

        # Un cajero (no staff) no puede reordenar categorías.
        cajero_user = User.objects.create_user(
            username="pos_fase2_cajero_reorder", password="password123"
        )
        cliente_cajero = Client()
        cliente_cajero.login(username=cajero_user.username, password="password123")
        self._activar_tenant(cliente_cajero, self.tenant)
        resp_cajero = cliente_cajero.post(
            url,
            data=json.dumps({"orden_ids": [cat_uno.id]}),
            content_type="application/json",
        )
        self.assertEqual(resp_cajero.status_code, 403)

        # IDs de otro tenant son rechazados sin mutar el otro restaurante.
        cat_ajena = Categoria.objects.create(
            restaurante=self.otro, nombre="CatAjena", orden=7
        )
        resp_cross = self.client.post(
            url,
            data=json.dumps({"orden_ids": [cat_ajena.id]}),
            content_type="application/json",
        )
        self.assertEqual(resp_cross.status_code, 400)
        cat_ajena.refresh_from_db()
        self.assertEqual(cat_ajena.orden, 7)

    def test_guardar_plato_valida_numero_carta_y_toggle_activo(self):
        cat = Categoria.objects.create(
            restaurante=self.tenant, nombre="CatCarta", orden=0
        )
        url_guardar = f"/r/{self.tenant.slug}/plato/guardar/"

        resp = self.client.post(
            url_guardar,
            data={
                "nombre": "Plato Carta 3.1",
                "valor": "7000",
                "categoria_id": cat.id,
                "numero_carta": "3.1",
                "descripcion": "Con papas fritas",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])

        plato = Plato.all_objects.get(
            restaurante=self.tenant, nombre="Plato Carta 3.1"
        )
        self.assertEqual(plato.numero_carta, "3.1")
        self.assertEqual(plato.descripcion, "Con papas fritas")

        resp_invalido = self.client.post(
            url_guardar,
            data={
                "nombre": "Plato Carta Invalida",
                "valor": "5000",
                "categoria_id": cat.id,
                "numero_carta": "abc",
            },
        )
        self.assertEqual(resp_invalido.status_code, 400)
        self.assertFalse(
            Plato.all_objects.filter(
                restaurante=self.tenant, nombre="Plato Carta Invalida"
            ).exists()
        )

        url_toggle = f"/r/{self.tenant.slug}/plato/toggle-activo/"
        resp_toggle = self.client.post(
            url_toggle,
            data=json.dumps({"id": plato.id}),
            content_type="application/json",
        )
        self.assertEqual(resp_toggle.status_code, 200, resp_toggle.content)
        self.assertFalse(resp_toggle.json()["activo"])
        plato.refresh_from_db()
        self.assertFalse(plato.activo)

        # Aislamiento: no se puede togglear un plato de otro tenant.
        plato_ajeno = Plato.objects.create(
            restaurante=self.otro, nombre="Plato Ajeno", valor=Decimal("3000.00")
        )
        resp_cross = self.client.post(
            url_toggle,
            data=json.dumps({"id": plato_ajeno.id}),
            content_type="application/json",
        )
        self.assertEqual(resp_cross.status_code, 404)
        plato_ajeno.refresh_from_db()
        self.assertTrue(plato_ajeno.activo)

    def test_toggle_plato_activo_rechaza_ids_invalidos(self):
        """IDs no numéricos, booleanos o no positivos deben devolver 400 (no 500)."""
        url_toggle = f"/r/{self.tenant.slug}/plato/toggle-activo/"
        plato = Plato.objects.create(
            restaurante=self.tenant, nombre="Plato ID Invalido", valor=Decimal("4500.00")
        )

        for payload in (
            {"id": "no-numerico"},
            {"id": True},
            {"id": -1},
            {"id": 0},
        ):
            resp = self.client.post(
                url_toggle,
                data=json.dumps(payload),
                content_type="application/json",
            )
            self.assertEqual(
                resp.status_code, 400, f"payload={payload!r} -> {resp.content!r}"
            )
            self.assertFalse(resp.json()["success"], f"payload={payload!r}")

        plato.refresh_from_db()
        self.assertTrue(plato.activo)
