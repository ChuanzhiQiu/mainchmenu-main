/**
 * Regresion: apertura automatica de la gaveta de dinero (cajon RJ11) por ESC/POS.
 *
 * Bug original: `buildEscPosFromData` emitia el corte `GS V 66 0` sin ningun pulso
 * `ESC p m t1 t2`. Como el Puente Local (`MainchPrintAgent`) escribe en el spooler
 * de Windows en modo "RAW", la opcion "abrir gaveta al imprimir" del driver nunca
 * se ejecutaba: la caja permanecia cerrada en cada venta.
 *
 * Este arnes ejecuta el JS REAL del template (no una copia) dentro de un sandbox
 * de Node y verifica el orden y los bytes exactos del pulso.
 *
 * Uso: node Menu/tests/js/print_drawer_escpos_test.js
 */
"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const RAIZ = path.resolve(__dirname, "..", "..", "..");
const BASE_HTML = path.join(RAIZ, "Menu", "templates", "Menu", "base.html");
const CONFIG_HTML = path.join(RAIZ, "Menu", "templates", "Menu", "configuracion.html");

const PIN2 = [0x1B, 0x70, 0x00, 0x32, 0xFA];
const PIN5 = [0x1B, 0x70, 0x01, 0x32, 0xFA];
const CUT = [0x1D, 0x56, 0x42, 0x00];

/* ------------------------------------------------------------------ helpers */

/** Indice de la primera aparicion de `seq` dentro de `arr`, o -1. */
function indiceDe(arr, seq) {
    for (let i = 0; i + seq.length <= arr.length; i++) {
        let ok = true;
        for (let j = 0; j < seq.length; j++) {
            if (arr[i + j] !== seq[j]) { ok = false; break; }
        }
        if (ok) return i;
    }
    return -1;
}

function contarSecuencia(arr, seq) {    let n = 0;
    for (let i = 0; i + seq.length <= arr.length; i++) {
        let ok = true;
        for (let j = 0; j < seq.length; j++) {
            if (arr[i + j] !== seq[j]) { ok = false; break; }
        }
        if (ok) n++;
    }
    return n;
}

/** Extrae el bloque `<script>` inline que define `window.MainchDirectPrint`.
 *  El template mezcla listeners de DOM (`document.addEventListener`) con el
 *  servicio; en el sandbox ese listener externo se descarta y solo se ejecuta
 *  la asignacion de `window.MainchDirectPrint`, que es codigo puro.
 */
function extraerScriptServicio(html) {
    const bloques = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)].map(m => m[1]);
    const bloque = bloques.find(b => b.indexOf("window.MainchDirectPrint") !== -1);
    assert.ok(bloque, "No se encontro el bloque <script> de window.MainchDirectPrint en base.html");
    const inicio = bloque.indexOf("window.MainchDirectPrint = {");
    assert.ok(inicio !== -1, "No se encontro la asignacion de window.MainchDirectPrint");
    // El objeto termina en la linea que cierra el literal: "        };".
    const fin = bloque.indexOf("\n        };", inicio);
    assert.ok(fin !== -1, "No se pudo delimitar el objeto MainchDirectPrint");
    return bloque.slice(inicio, fin + "\n        };".length);
}

/** Extrae la funcion `generarEscPosTicket` de configuracion.html (hasta el cierre de la funcion). */
function extraerGenerarEscPosTicket(html) {
    const inicio = html.indexOf("function generarEscPosTicket(datos) {");
    assert.ok(inicio !== -1, "No se encontro generarEscPosTicket en configuracion.html");
    const fin = html.indexOf("\n    }", inicio);
    assert.ok(fin !== -1, "No se pudo delimitar el fin de generarEscPosTicket");
    return html.slice(inicio, fin + "\n    }".length);
}

/**
 * Crea un sandbox con `window.MainchDirectPrint` listo.
 * `prefs` simula el localStorage del equipo; `opts` controla los mocks de red.
 */
function crearEntorno(prefs = {}, opts = {}) {
    const store = Object.assign({}, prefs);
    const peticiones = [];

    const localStorage = {
        getItem(clave) {
            return Object.prototype.hasOwnProperty.call(store, clave) ? String(store[clave]) : null;
        },
        setItem(clave, valor) { store[clave] = String(valor); },
        removeItem(clave) { delete store[clave]; },
    };

    // `navigator.usb` / `navigator.serial` solo existen si la prueba los simula.
    const nav = {};
    if (opts.usb) nav.usb = opts.usb;
    if (opts.serial) nav.serial = opts.serial;

    const fetch = async (url, init = {}) => {
        peticiones.push({ url: String(url), init });
        if (opts.fetchImpl) return opts.fetchImpl(String(url), init);
        if (String(url).includes("/health")) {
            return { ok: false, status: 503, json: async () => ({}) };
        }
        return { ok: true, status: 200, json: async () => ({ success: true }) };
    };

    const sandbox = {
        // Los fallos de motor esperados se registran con console.warn: se silencian
        // para que la salida del arnes quede legible.
        console: Object.assign(Object.create(console), { warn() {} }),
        localStorage,
        fetch,
        btoa: (bin) => Buffer.from(bin, "binary").toString("base64"),
        atob: (b64) => Buffer.from(b64, "base64").toString("binary"),
        Uint8Array,
        TextEncoder,
        AbortController,
        setTimeout,
        clearTimeout,
        navigator: nav,
        document: { addEventListener() {}, getElementById() { return null; } },
        showToast: () => {},
    };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;

    const html = fs.readFileSync(BASE_HTML, "utf8");
    vm.createContext(sandbox);
    vm.runInContext(extraerScriptServicio(html), sandbox, { filename: "base.html:MainchDirectPrint" });

    return { sandbox, servicio: sandbox.MainchDirectPrint, peticiones, store };
}

const ORDEN = {
    id: 101,
    restaurante_nombre: "Mainch Test",
    fecha: "2026-12-10 13:00",
    cliente: "Cliente Prueba",
    mesa: "4",
    tipo_servicio: "Salón",
    tipo_pago: "Efectivo",
    items: [{ cantidad: 2, nombre: "Empanada de pino", subtotal: 3000 }],
    descuento: 0,
    total: 3000,
};

function bytesDe(u8) { return Array.from(u8); }

function ticketCon(servicio, opciones) {
    return bytesDe(servicio.buildEscPosFromData(ORDEN, opciones));
}

/* ------------------------------------------------------------------- tests */

const pruebas = [];
function test(nombre, fn) { pruebas.push({ nombre, fn }); }

test("default (localStorage vacio): ESC p Pin 2 despues del texto y antes del corte", () => {
    const { servicio } = crearEntorno({});
    // El objeto se crea en el realm del sandbox: se compara su forma serializada.
    assert.strictEqual(JSON.stringify(servicio.getDrawerConfig()), JSON.stringify({ enabled: true, pin: "pin2" }));

    const bytes = ticketCon(servicio);

    const posPin2 = indiceDe(bytes, PIN2);
    const posCorte = indiceDe(bytes, CUT);
    assert.ok(posPin2 !== -1, "Falta el pulso ESC p del Pin 2");
    assert.ok(posCorte !== -1, "Falta el corte GS V 66 0");
    assert.ok(posPin2 < posCorte, "El pulso debe emitirse ANTES del corte");
    // CP850 + texto de la comanda antes del pulso (cabezal inactivo).
    assert.ok(indiceDe(bytes, [0x1B, 0x74, 0x02]) !== -1, "Falta ESC t 2 (CP850)");
    assert.ok(indiceDe(bytes, [0x43, 0x4F, 0x4D, 0x41, 0x4E, 0x44, 0x41]) !== -1, "Falta el texto COMANDA");
    assert.ok(posPin2 > indiceDe(bytes, [0x43, 0x4F, 0x4D, 0x41, 0x4E, 0x44, 0x41]), "El pulso debe ir despues del texto");
    assert.strictEqual(contarSecuencia(bytes, PIN2), 1, "Debe haber exactamente un pulso");
});

test("Pin 5 configurado: emite ESC p 1 t1 t2", () => {
    const { servicio } = crearEntorno({ mainch_gaveta_pin: "pin5" });
    assert.strictEqual(servicio.getDrawerConfig().pin, "pin5");

    const bytes = ticketCon(servicio);
    assert.ok(indiceDe(bytes, PIN5) !== -1, "Falta el pulso ESC p del Pin 5");
    assert.strictEqual(indiceDe(bytes, PIN2), -1, "No debe emitirse el pulso del Pin 2");
});

test("Ambos pines: Pin 2 seguido de Pin 5 (10 bytes)", () => {
    const { servicio } = crearEntorno({ mainch_gaveta_pin: "ambos" });

    const bytes = ticketCon(servicio);
    const combinado = PIN2.concat(PIN5);
    const pos = indiceDe(bytes, combinado);
    assert.ok(pos !== -1, "Debe emitirse Pin 2 + Pin 5 consecutivos");
    assert.ok(pos < indiceDe(bytes, CUT), "El pulso doble debe ir antes del corte");

    const kick = bytesDe(servicio.buildDrawerKickBytes());
    assert.strictEqual(kick.length, 10);
    assert.deepStrictEqual(kick, combinado);
});

test("Valor desconocido de pin cae a pin2", () => {
    const { servicio } = crearEntorno({ mainch_gaveta_pin: "PIN9" });
    assert.strictEqual(servicio.getDrawerConfig().pin, "pin2");
    assert.deepStrictEqual(bytesDe(servicio.buildDrawerKickBytes()), PIN2);
});

test("Deshabilitado: sin pulso ESC p, pero mantiene CP850 y corte", () => {
    const { servicio } = crearEntorno({ mainch_abrir_gaveta: "0" });
    assert.strictEqual(JSON.stringify(servicio.getDrawerConfig()), JSON.stringify({ enabled: false, pin: "pin2" }));

    const bytes = ticketCon(servicio);
    assert.strictEqual(indiceDe(bytes, PIN2), -1, "No debe emitir ESC p del Pin 2");
    assert.strictEqual(indiceDe(bytes, PIN5), -1, "No debe emitir ESC p del Pin 5");
    // Ningun 0x1B 0x70 en absoluto.
    for (let i = 0; i < bytes.length - 1; i++) {
        assert.ok(!(bytes[i] === 0x1B && bytes[i + 1] === 0x70), "ESC p presente con gaveta deshabilitada");
    }
    assert.ok(indiceDe(bytes, [0x1B, 0x74, 0x02]) !== -1, "Debe conservar ESC t 2 (CP850)");
    assert.ok(indiceDe(bytes, CUT) !== -1, "Debe conservar el corte GS V 66 0");
});

test("Override explicito options.openDrawer false/true", () => {
    const { servicio } = crearEntorno({});

    const sinPulso = ticketCon(servicio, { openDrawer: false });
    assert.strictEqual(indiceDe(sinPulso, PIN2), -1, "openDrawer=false debe omitir el pulso");
    assert.ok(indiceDe(sinPulso, CUT) !== -1);

    const { servicio: servicioApagado } = crearEntorno({ mainch_abrir_gaveta: "0" });
    const forzado = ticketCon(servicioApagado, { openDrawer: true });
    assert.ok(indiceDe(forzado, PIN2) !== -1, "openDrawer=true debe forzar el pulso");
    assert.ok(indiceDe(forzado, PIN2) < indiceDe(forzado, CUT));

    const pinForzado = ticketCon(servicioApagado, { openDrawer: true, drawerPin: "pin5" });
    assert.ok(indiceDe(pinForzado, PIN5) !== -1, "drawerPin debe respetarse");
});

test("buildDrawerKickBytes: pulso estandar ESC p m t1 t2", () => {
    const { servicio } = crearEntorno({});
    assert.deepStrictEqual(bytesDe(servicio.buildDrawerKickBytes("pin2")), [0x1B, 0x70, 0x00, 0x32, 0xFA]);
    assert.deepStrictEqual(bytesDe(servicio.buildDrawerKickBytes("pin5")), [0x1B, 0x70, 0x01, 0x32, 0xFA]);
    assert.deepStrictEqual(
        bytesDe(servicio.buildDrawerKickBytes("ambos")),
        [0x1B, 0x70, 0x00, 0x32, 0xFA, 0x1B, 0x70, 0x01, 0x32, 0xFA]
    );
});

test("openCashDrawer: POST base64 [1B 40 1B 70 00 32 FA] al Puente Local", async () => {
    const { servicio, peticiones } = crearEntorno({}, {
        fetchImpl: async () => ({ ok: true, status: 200, json: async () => ({ success: true, bytes_written: 7 }) }),
    });

    const resultado = await servicio.openCashDrawer("pin2");

    assert.strictEqual(resultado.engine, "local_agent");
    const envio = peticiones.find(p => p.url.endsWith("/print"));
    assert.ok(envio, "Debe llamar a /print del Puente Local");
    assert.strictEqual(envio.url, "http://127.0.0.1:9100/print");
    const cuerpo = JSON.parse(envio.init.body);
    const enviado = Array.from(Buffer.from(cuerpo.raw_base64, "base64"));
    assert.deepStrictEqual(enviado, [0x1B, 0x40, 0x1B, 0x70, 0x00, 0x32, 0xFA]);
});

test("openCashDrawer: sin motores disponibles lanza error informativo", async () => {
    const { servicio } = crearEntorno({ mainch_local_agent_enabled: "0" });

    // El Error se construye dentro del realm del sandbox: se valida por mensaje.
    await assert.rejects(
        () => servicio.openCashDrawer(),
        (err) => /No hay puente local ni impresora ESC\/POS conectada para abrir la caja\./.test(String(err && err.message))
    );
});

test("openCashDrawer: cae a WebUSB cuando el Puente Local falla", async () => {
    const escrituras = [];
    const dispositivo = {
        opened: false,
        configuration: {
            interfaces: [{
                interfaceNumber: 0,
                claimed: false,
                alternate: { endpoints: [{ direction: "out", endpointNumber: 3 }] },
            }],
        },
        async open() { this.opened = true; },
        async selectConfiguration() {},
        async claimInterface() {},
        async transferOut(ep, payload) { escrituras.push({ ep, bytes: Array.from(payload) }); },
    };

    const { servicio } = crearEntorno({}, {
        fetchImpl: async (url) => {
            if (String(url).includes("/health")) return { ok: false, status: 503, json: async () => ({}) };
            return { ok: false, status: 500, json: async () => ({ success: false, error: "spooler ocupado" }) };
        },
        usb: { getDevices: async () => [dispositivo] },    });

    const resultado = await servicio.openCashDrawer("pin5");
    assert.strictEqual(resultado.engine, "webusb");
    assert.deepStrictEqual(escrituras[0].bytes, [0x1B, 0x40, 0x1B, 0x70, 0x01, 0x32, 0xFA]);
});

test("generarEscPosTicket (configuracion.html): incluye ESC p antes del corte solo si esta activo", () => {
    const htmlConfig = fs.readFileSync(CONFIG_HTML, "utf8");
    const codigo = extraerGenerarEscPosTicket(htmlConfig);

    const ejecutar = (prefs) => {
        const { sandbox } = crearEntorno(prefs);
        const generador = vm.runInContext(`(${codigo.replace(/^function generarEscPosTicket/, "function")})`, sandbox);
        return bytesDe(generador({
            restaurante_nombre: "Mainch Test",
            orden_id: "PRUEBA",
            cliente: "Cajero",
            tipo_servicio: "Puente Local",
            items: [{ cantidad: 1, nombre: "Café", subtotal: 1500 }],
            total: 1500,
        }));
    };

    const activo = ejecutar({});
    const posPin2 = indiceDe(activo, PIN2);
    const posCorte = indiceDe(activo, CUT);
    assert.ok(posPin2 !== -1, "El ticket de prueba debe incluir el pulso ESC p");
    assert.ok(posCorte !== -1, "El ticket de prueba debe incluir el corte");
    assert.ok(posPin2 < posCorte, "El pulso debe ir antes del corte");
    assert.ok(indiceDe(activo, [0x1B, 0x74, 0x02]) !== -1, "Debe fijar CP850 con ESC t 2");
    // CP850: "é" -> 0x82 (encoder real, no UTF-8).
    assert.ok(activo.indexOf(0x82) !== -1, "El texto debe codificarse en CP850 (é -> 0x82)");

    const inactivo = ejecutar({ mainch_abrir_gaveta: "0" });
    assert.strictEqual(indiceDe(inactivo, PIN2), -1, "Sin apertura automatica no debe emitirse ESC p");
    assert.ok(indiceDe(inactivo, CUT) !== -1, "El corte debe mantenerse");
});

test("comanda modificada: imprime *** COMANDA MODIFICADA *** y el delta de CAMBIOS", () => {
    const { servicio } = crearEntorno({});
    const datos = Object.assign({}, ORDEN, {
        editada: true,
        veces_editada: 1,
        cambios: ["+2 Empanada", "-1 Bebida"],
    });

    const bytes = bytesDe(servicio.buildEscPosFromData(datos));
    const texto = Buffer.from(bytes).toString("latin1");

    assert.ok(texto.indexOf("*** COMANDA MODIFICADA ***") !== -1, "Falta el aviso de comanda modificada");
    assert.ok(texto.indexOf("CAMBIOS:") !== -1, "Falta el bloque CAMBIOS:");
    assert.ok(texto.indexOf("+2 Empanada") !== -1, "Falta la linea de delta '+2 Empanada'");
    assert.ok(texto.indexOf("-1 Bebida") !== -1, "Falta la linea de delta '-1 Bebida'");
});

test("openDrawer explicito false: sin pulso ESC p, conservando el corte", () => {
    const { servicio } = crearEntorno({});

    const bytes = bytesDe(servicio.buildEscPosFromData(ORDEN, { openDrawer: false }));

    assert.strictEqual(indiceDe(bytes, PIN2), -1, "No debe emitirse el pulso ESC p del Pin 2");
    assert.strictEqual(indiceDe(bytes, PIN5), -1, "No debe emitirse el pulso ESC p del Pin 5");
    assert.ok(indiceDe(bytes, CUT) !== -1, "El corte de papel debe mantenerse");
});

/* ------------------- Tarea 4: notas en negrita + WhatsApp ----------------- */

const BOLD_ON = [0x1B, 0x45, 0x01];
const BOLD_OFF = [0x1B, 0x45, 0x00];

function textoDe(bytes) { return Buffer.from(bytes).toString("latin1"); }

test("item.notas se emite en NEGRITA (ESC E 1 ... ESC E 0) bajo el item", () => {
    const { servicio } = crearEntorno({});
    const datos = Object.assign({}, ORDEN, {
        items: [
            { cantidad: 1, nombre: "Bao zi", subtotal: 2500, notas: "sin cebolla" },
            { cantidad: 2, nombre: "Te helado", subtotal: 2400, notas: "   " },
        ],
    });

    const bytes = bytesDe(servicio.buildEscPosFromData(datos));
    const texto = textoDe(bytes);

    const posItem = texto.indexOf("1x Bao zi");
    const posNota = texto.indexOf("* sin cebolla");
    assert.ok(posItem !== -1, "Falta la linea del item");
    assert.ok(posNota !== -1, "Falta la nota del item en el ticket");
    assert.ok(posNota > posItem, "La nota debe ir debajo del item");

    // Localizar el BOLD_ON inmediatamente anterior a la nota y el BOLD_OFF posterior.
    let boldOnAntes = -1;
    for (let i = posNota; i >= 0; i--) {
        if (bytes[i] === 0x1B && bytes[i + 1] === 0x45 && bytes[i + 2] === 0x01) { boldOnAntes = i; break; }
    }
    assert.ok(boldOnAntes !== -1 && boldOnAntes < posNota, "La nota debe abrirse con ESC E 1");
    const boldOffDespues = indiceDe(bytes.slice(posNota), BOLD_OFF);
    assert.ok(boldOffDespues !== -1, "La nota debe cerrarse con ESC E 0");

    // Nota vacia / solo espacios: no genera linea de nota.
    assert.strictEqual(texto.indexOf("*   \n"), -1, "Nota en blanco no debe imprimirse");
});

test("WhatsApp: imprime cabecera negrita con FOLIO externo y telefono", () => {
    const { servicio } = crearEntorno({});
    const datos = Object.assign({}, ORDEN, {
        canal_venta: "Whatsapp",
        order_id_externo: "ORD-261216-A1B2",
        telefono_cliente: "+56912345678",
    });

    const bytes = bytesDe(servicio.buildEscPosFromData(datos));
    const texto = textoDe(bytes);

    assert.ok(texto.indexOf("WHATSAPP") !== -1, "Falta la cabecera WHATSAPP");
    assert.ok(texto.indexOf("ORD-261216-A1B2") !== -1, "Falta el folio externo");
    assert.ok(texto.indexOf("+56912345678") !== -1, "Falta el telefono");

    const posCabecera = texto.indexOf("WHATSAPP");
    let boldOn = -1;
    for (let i = posCabecera; i >= 0; i--) {
        if (bytes[i] === 0x1B && bytes[i + 1] === 0x45 && bytes[i + 2] === 0x01) { boldOn = i; break; }
    }
    assert.ok(boldOn !== -1 && boldOn < posCabecera, "La cabecera WhatsApp debe ir en negrita");
});

test("KDS WhatsApp con { openDrawer: false }: CERO bytes ESC p aunque la gaveta este activa", () => {
    // localStorage con gaveta habilitada (default): el override debe prevalecer.
    const { servicio } = crearEntorno({ mainch_abrir_gaveta: "1", mainch_gaveta_pin: "ambos" });
    const datos = Object.assign({}, ORDEN, {
        canal_venta: "Whatsapp",
        order_id_externo: "ORD-261216-A1B2",
        telefono_cliente: "+56912345678",
        items: [{ cantidad: 1, nombre: "Bao zi", subtotal: 2500, notas: "extra palta" }],
    });

    const bytes = bytesDe(servicio.buildEscPosFromData(datos, { openDrawer: false }));

    for (let i = 0; i < bytes.length - 1; i++) {
        assert.ok(!(bytes[i] === 0x1B && bytes[i + 1] === 0x70), "ESC p presente en comanda KDS");
    }
    assert.strictEqual(indiceDe(bytes, PIN2), -1);
    assert.strictEqual(indiceDe(bytes, PIN5), -1);
    assert.ok(indiceDe(bytes, CUT) !== -1, "El corte debe mantenerse");
});

/* ------------------------------------------------------------------- runner */

(async () => {
    let fallos = 0;
    for (const { nombre, fn } of pruebas) {
        try {
            await fn();
            console.log(`  ok  ${nombre}`);
        } catch (err) {
            fallos++;
            console.error(`FAIL  ${nombre}`);
            console.error(`      ${(err && err.message) || err}`);
        }
    }

    console.log(`\n${pruebas.length - fallos}/${pruebas.length} pruebas OK`);
    process.exit(fallos === 0 ? 0 : 1);
})();
