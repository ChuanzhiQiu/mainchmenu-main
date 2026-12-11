"""Tests del Puente Local de Impresión (MainchPrintAgent).

Levanta el agente real en un puerto efímero en modo dry-run y verifica contratos
HTTP: CORS/PNA, health, listado de impresoras y envío de bytes ESC/POS.
"""

import base64
import importlib.util
import json
import shutil
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

AGENT_PATH = Path(settings.BASE_DIR) / "print_agent" / "mainch_print_agent.py"


def _load_agent_module():
    spec = importlib.util.spec_from_file_location("mainch_print_agent", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = _load_agent_module()


class MainchPrintAgentTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = agent.create_server(host="127.0.0.1", port=0, dry_run=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = cls.server.server_address[:2]
        cls.base_url = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        super().tearDownClass()

    def _request(self, path, method="GET", body=None):
        """Devuelve (status, headers, payload) tolerando respuestas 4xx."""
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                raw = res.read()
                return res.status, dict(res.headers), raw
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_options_print_returns_204_with_cors_and_pna_headers(self):
        status, headers, raw = self._request("/print", method="OPTIONS")

        self.assertEqual(status, 204)
        self.assertEqual(raw, b"")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        self.assertEqual(headers.get("Access-Control-Allow-Private-Network"), "true")
        self.assertEqual(headers.get("Access-Control-Allow-Methods"), "GET, POST, OPTIONS")
        self.assertEqual(headers.get("Access-Control-Allow-Headers"), "Content-Type, Authorization")

    def test_health_reports_ok(self):
        status, headers, raw = self._request("/health")

        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")
        payload = json.loads(raw)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["version"], agent.VERSION)
        self.assertEqual(payload["platform"], agent.sys.platform)
        self.assertIs(payload["dry_run"], True)
        self.assertIn("default_printer", payload)

    def test_printers_returns_list(self):
        status, _, raw = self._request("/printers")

        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertIsInstance(payload["printers"], list)
        self.assertIn("default_printer", payload)

    def test_print_sends_exact_raw_bytes_in_dry_run(self):
        self.server.last_print_job = None
        raw_bytes = b"\x1b@\x1b\x61\x01COMANDA #77\n\x1dV\x42\x00"
        payload = {
            "printer": "EPSON TM-T20III",
            "raw_base64": base64.b64encode(raw_bytes).decode("ascii"),
        }

        status, _, raw = self._request("/print", method="POST", body=payload)

        self.assertEqual(status, 200)
        respuesta = json.loads(raw)
        self.assertIs(respuesta["success"], True)
        self.assertEqual(respuesta["printer"], "EPSON TM-T20III")
        self.assertEqual(respuesta["bytes_written"], len(raw_bytes))
        self.assertIsNotNone(self.server.last_print_job)
        self.assertEqual(self.server.last_print_job["bytes"], raw_bytes)
        self.assertEqual(self.server.last_print_job["printer"], "EPSON TM-T20III")

    def test_print_preserves_drawer_kick_pin2_bytes(self):
        """El pulso ESC p del Pin 2 debe llegar intacto al spooler (modo RAW).

        El Puente Local escribe en el spooler de Windows en modo "RAW": cualquier
        byte reescrito o descartado aqui rompe la apertura de la gaveta, porque el
        driver nunca ve el flujo ESC/POS para aplicarlo por su cuenta.
        """
        self.server.last_print_job = None
        pulso_pin2 = b"\x1b\x70\x00\x32\xfa"
        raw_bytes = b"\x1b@\x1bt\x02COMANDA #1\n\n\n\n" + pulso_pin2 + b"\x1dV\x42\x00"

        status, _, raw = self._request(
            "/print",
            method="POST",
            body={"printer": "EPSON TM-T20III", "raw_base64": base64.b64encode(raw_bytes).decode("ascii")},
        )

        self.assertEqual(status, 200)
        self.assertIs(json.loads(raw)["success"], True)
        enviado = self.server.last_print_job["bytes"]
        self.assertEqual(enviado, raw_bytes)
        self.assertIn(pulso_pin2, enviado)
        # Orden correcto: pulso despues del texto y antes del corte.
        self.assertLess(enviado.index(pulso_pin2), enviado.index(b"\x1dV\x42\x00"))

    def test_print_preserves_drawer_kick_pin5_and_dual_pulse(self):
        self.server.last_print_job = None
        pulso_pin5 = b"\x1b\x70\x01\x32\xfa"
        raw_bytes = b"\x1b@\x1b\x70\x01\x32\xfa\x1dV\x42\x00"
        self._request(
            "/print",
            method="POST",
            body={"raw_base64": base64.b64encode(raw_bytes).decode("ascii")},
        )
        self.assertEqual(self.server.last_print_job["bytes"], raw_bytes)
        self.assertIn(pulso_pin5, self.server.last_print_job["bytes"])

        self.server.last_print_job = None
        dual = b"\x1b@\x1b\x70\x00\x32\xfa\x1b\x70\x01\x32\xfa\x1dV\x42\x00"
        self._request(
            "/print",
            method="POST",
            body={"raw_base64": base64.b64encode(dual).decode("ascii")},
        )
        self.assertEqual(self.server.last_print_job["bytes"], dual)

    def test_print_rejects_missing_base64(self):
        status, _, raw = self._request("/print", method="POST", body={"printer": "X"})

        self.assertEqual(status, 400)
        self.assertIs(json.loads(raw)["success"], False)

    def test_print_rejects_invalid_base64(self):
        payload = {"raw_base64": "esto no es base64 !!!"}

        status, _, raw = self._request("/print", method="POST", body=payload)

        self.assertEqual(status, 400)
        self.assertIs(json.loads(raw)["success"], False)

    def test_print_rejects_invalid_json(self):
        req = urllib.request.Request(
            f"{self.base_url}/print",
            data=b"{no-es-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                status = res.status
                body = res.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = exc.read()

        self.assertEqual(status, 400)
        self.assertIs(json.loads(body)["success"], False)


class CashDrawerFrontendTests(SimpleTestCase):
    """Regresion de la apertura automatica de gaveta desde el POS.

    El arnes de Node ejecuta el JS real de los templates (no una copia) y verifica
    los bytes ESC p y su posicion relativa al corte. Si `node` no esta instalado,
    la ejecucion se omite pero las aserciones estaticas sobre el HTML siguen vigentes.
    """

    BASE_DIR = Path(settings.BASE_DIR)
    HARNESS = BASE_DIR / "Menu" / "tests" / "js" / "print_drawer_escpos_test.js"
    BASE_HTML = BASE_DIR / "Menu" / "templates" / "Menu" / "base.html"
    CONFIG_HTML = BASE_DIR / "Menu" / "templates" / "Menu" / "configuracion.html"

    def test_base_html_builds_standard_escpos_drawer_pulse(self):
        html = self.BASE_HTML.read_text(encoding="utf-8")
        self.assertIn("buildDrawerKickBytes", html)
        self.assertIn("getDrawerConfig", html)
        self.assertIn("openCashDrawer", html)
        self.assertIn("CMD_P = 0x70", html)
        self.assertIn('localStorage.getItem("mainch_abrir_gaveta") !== "0"', html)

    def test_configuracion_html_has_cash_drawer_controls(self):
        html = self.CONFIG_HTML.read_text(encoding="utf-8")
        for elemento in ("cfg-abrir-gaveta", "select-gaveta-pin", "btn-test-abrir-gaveta"):
            self.assertIn(f'id="{elemento}"', html, f"Falta el control #{elemento} de gaveta")
        self.assertIn("inicializarGavetaDinero", html)
        for valor in ('value="pin2"', 'value="pin5"', 'value="ambos"'):
            self.assertIn(valor, html)

    def test_comanda_auto_imprime_solo_al_crear_orden(self):
        """La auto-impresión de comanda ocurre una única vez, al crear la orden.

        pedidos_crear.html es el único punto de entrada con auto-impresión;
        completar/despachar en el KDS (inicio.html) no debe reimprimir.
        """
        creacion_html = (self.BASE_DIR / "Menu" / "templates" / "Menu" / "pedidos_crear.html").read_text(encoding="utf-8")
        self.assertIn("printOrderDirectly", creacion_html, "pedidos_crear.html debe auto-imprimir la comanda al crear la orden")

        kds_html = (self.BASE_DIR / "Menu" / "templates" / "Menu" / "inicio.html").read_text(encoding="utf-8")
        self.assertNotIn("printOrderDirectly", kds_html, "inicio.html no debe reimprimir la comanda al completar/despachar en el KDS")

    def test_js_harness_passes(self):
        if not shutil.which("node"):
            self.skipTest("node no esta en PATH: se omite el arnes de gaveta ESC/POS")
        self.assertTrue(self.HARNESS.exists(), f"Falta el arnes {self.HARNESS}")

        proc = subprocess.run(
            [shutil.which("node"), str(self.HARNESS)],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(self.BASE_DIR),
        )
        self.assertEqual(proc.returncode, 0, f"Arnes de gaveta fallo:\n{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}")
        self.assertIn("pruebas OK", proc.stdout)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
