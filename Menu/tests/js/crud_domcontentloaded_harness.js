/**
 * Arnes minimo de DOM para ejecutar el callback `DOMContentLoaded` de
 * `Menu/templates/Menu/crud.html` sin navegador.
 *
 * Reproduce el comportamiento del navegador que causaba el bug: si un modulo
 * opcional esta apagado (`modulo_delivery=False`, `modulo_inventario=False`,...)
 * el elemento no existe en el HTML y `document.getElementById` devuelve `null`.
 * Cualquier `.addEventListener()` sobre ese `null` lanza `TypeError` y aborta el
 * resto del callback, dejando sin listener a `#btn-crear-plato`, `.btn-editar-plato`
 * y `#btn-crear-menu`.
 *
 * Uso: node crud_domcontentloaded_harness.js <payload.json>
 * El payload es { html, scripts: [string], required_ids: [string] }.
 * Responde por stdout un JSON { errores: [...], faltantes: [...], attached: [...] }.
 */
"use strict";

const fs = require("fs");
const vm = require("vm");

const payload = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const html = payload.html || "";
const scripts = payload.scripts || [];

/* ---------------- 1. Inventario de ids y clases del HTML renderizado -------- */

const ids = new Set();
const classes = new Set();
for (const m of html.matchAll(/\bid="([^"]+)"/g)) ids.add(m[1]);
for (const m of html.matchAll(/\bclass="([^"]*)"/g)) {
    m[1].split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
}

/** data-* por id, para que los botones lleven su `dataset` como en el navegador. */
const datasetById = {};
for (const m of html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)) {
    const attrs = {};
    for (const a of m[0].matchAll(/\bdata-([a-z0-9-]+)="([^"]*)"/g)) {
        attrs[a[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = a[2];
    }
    datasetById[m[1]] = attrs;
}

/** data-* agregados por clase para `.btn-editar-plato`, `.btn-ver-price-tiers`, etc. */
const datasetByClass = {};
for (const m of html.matchAll(/<[^>]*\bclass="([^"]*)"[^>]*>/g)) {
    const attrs = {};
    for (const a of m[0].matchAll(/\bdata-([a-z0-9-]+)="([^"]*)"/g)) {
        attrs[a[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = a[2];
    }
    m[1].split(/\s+/).filter(Boolean).forEach((c) => {
        datasetByClass[c] = Object.assign({}, datasetByClass[c] || {}, attrs);
    });
}

/* ---------------- 2. Elemento / documento simulados ------------------------ */

const attachedIds = new Set();

function makeClassList(initial) {
    const set = new Set(initial || []);
    return {
        add(...cs) { cs.forEach((c) => set.add(c)); },
        remove(...cs) { cs.forEach((c) => set.delete(c)); },
        toggle(c, force) {
            const on = force === undefined ? !set.has(c) : !!force;
            if (on) set.add(c); else set.delete(c);
            return on;
        },
        contains(c) { return set.has(c); },
    };
}

function makeElement(selector, tagName) {
    const isId = selector.startsWith("#");
    const isClass = selector.startsWith(".");
    const name = isId || isClass ? selector.slice(1) : "";

    const el = {
        tagName: String(tagName || "div").toUpperCase(),
        id: isId ? name : "",
        className: isClass ? name : "",
        style: {},
        children: [],
        options: [],
        selectedIndex: 0,
        value: "",
        textContent: "",
        innerHTML: "",
        disabled: false,
        checked: false,
        type: "",
        name: "",
        hidden: false,
        title: "",
    };
    el.dataset = Object.assign(
        {},
        isId ? datasetById[name] || {} : {},
        isClass ? datasetByClass[name] || {} : {}
    );
    el.classList = makeClassList(isClass ? [name] : []);

    el.addEventListener = () => {
        if (el.id) attachedIds.add(el.id);
    };
    el.removeEventListener = () => {};
    el.remove = () => {};
    el.appendChild = () => {};
    el.insertBefore = () => {};
    el.moveBefore = undefined; // fuerza la rama insertBefore del JS
    el.removeChild = () => {};
    el.replaceChildren = () => {};
    el.setAttribute = (k, v) => { if (k === "id") el.id = v; };
    el.getAttribute = () => null;
    el.removeAttribute = () => {};
    el.matches = () => false;
    el.closest = () => null;
    el.reset = () => {};
    el.focus = () => {};
    el.click = () => {};
    el.requestSubmit = () => {};

    el.querySelector = (sel) => {
        if (sel.startsWith(".")) return classes.has(sel.slice(1)) ? makeElement(sel) : null;
        if (sel.startsWith("#")) return document.getElementById(sel.slice(1));
        return makeElement(sel);
    };
    el.querySelectorAll = (sel) => {
        if (sel.startsWith(".")) {
            const cls = sel.slice(1);
            return classes.has(cls) ? [makeElement(sel), makeElement(sel)] : [];
        }
        if (sel.startsWith("#")) {
            const found = document.getElementById(sel.slice(1));
            return found ? [found] : [];
        }
        return [];
    };

    return el;
}

const document = {
    cookie: "csrftoken=test-token",
    readyState: "loading",
    _readyHandlers: [],
    body: makeElement("body", "body"),
    documentElement: makeElement("html", "html"),
    getElementById(id) {
        return ids.has(id) ? makeElement("#" + id) : null;
    },
    querySelector(sel) {
        if (sel.startsWith("#")) return this.getElementById(sel.slice(1));
        if (sel.startsWith(".")) return classes.has(sel.slice(1)) ? makeElement(sel) : null;
        return makeElement(sel);
    },
    querySelectorAll(sel) {
        if (sel.startsWith(".")) {
            const cls = sel.slice(1);
            return classes.has(cls) ? [makeElement(sel), makeElement(sel)] : [];
        }
        if (sel.startsWith("#")) {
            const found = this.getElementById(sel.slice(1));
            return found ? [found] : [];
        }
        return [];
    },
    createElement(tag) { return makeElement("", tag); },
    createTextNode(text) { return { textContent: text }; },
    addEventListener(tipo, fn) {
        if (tipo === "DOMContentLoaded") this._readyHandlers.push(fn);
    },
    removeEventListener() {},
};

/* ---------------- 3. Sandbox y ejecucion ---------------------------------- */

const noop = () => {};
const fetchStub = () => Promise.resolve({
    ok: true,
    status: 200,
    json: () => Promise.resolve({ success: false, message: "stub" }),
    text: () => Promise.resolve(""),
});

const windowObj = {
    document,
    location: { reload: noop, href: "http://localhost/" },
    addEventListener: noop,
    removeEventListener: noop,
    setTimeout: (fn) => { fn(); return 0; },
    clearTimeout: noop,
    setInterval: () => 0,
    clearInterval: noop,
    requestAnimationFrame: noop,
    confirm: () => false,
    alert: noop,
    fetch: fetchStub,
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    sessionStorage: { getItem: () => null, setItem: noop, removeItem: noop },
    matchMedia: () => ({ matches: false, addEventListener: noop, addListener: noop }),
    lucide: undefined,    // lucide aun no cargado
    showToast: undefined, // toast aun no cargado
};
windowObj.window = windowObj;
windowObj.self = windowObj;
windowObj.globalThis = windowObj;

const sandbox = Object.assign(Object.create(null), windowObj, { document, console });
const ctx = vm.createContext(sandbox);

const errores = [];

scripts.forEach((code, idx) => {
    try {
        vm.runInContext(code, ctx, { filename: `crud-script-${idx}.js` });
    } catch (e) {
        errores.push(`script ${idx} (evaluacion): ${e && e.message}`);
    }
});

document._readyHandlers.forEach((fn, idx) => {
    try {
        fn();
    } catch (e) {
        errores.push(`DOMContentLoaded handler ${idx}: ${e && e.message}`);
    }
});

const required = payload.required_ids || [];
const faltantes = required.filter((id) => !attachedIds.has(id));

process.stdout.write(JSON.stringify({
    errores,
    faltantes,
    attached: Array.from(attachedIds).sort(),
    ids_disponibles: Array.from(ids).sort(),
}));
