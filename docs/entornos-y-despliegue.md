# Entornos y Despliegue — POS Mainch

Guía operativa de los 3 entornos aislados (Local, Staging, Producción) y de las
migraciones automáticas vía GitHub Actions.

---

## 1. Arquitectura de entornos (resumen)

| | **Local** | **Staging** | **Producción** |
|---|---|---|---|
| **Rama** | `feat/*` | `staging` | `main` (protegida) |
| **Ejecución** | `runserver` en tu máquina | Vercel *Preview* / `staging.pos.mainch.cl` | Vercel *Production* / `pos.mainch.cl` |
| **Base de datos** | PostgreSQL 16 (OrbStack + `docker-compose.yml`) | Proyecto Supabase **separado** | Supabase producción |
| **`APP_ENV`** | `local` | `staging` | `production` |
| **Banner** | Azul (no producción) | Ámbar (no producción) | Sin banner |
| **SEO** | `X-Robots-Tag: noindex, nofollow` | `X-Robots-Tag: noindex, nofollow` | Indexable |
| **Migraciones** | Manuales (`manage.py migrate`) | **Automáticas** (GitHub Actions al push) | **Manuales** (`workflow_dispatch` confirmado) |
| **Protección** | — | Vercel Deployment Protection | Ramas protegidas + revisión |

> Regla de oro: **ningún dato ni secreto de producción debe llegar a staging**.

---

## 2. Entorno Local con PostgreSQL (OrbStack + Docker)

```bash
orb start                  # o abrir la app OrbStack
docker compose up -d       # Postgres 16 -> localhost:5432 (base mainch_dev)
cp .env.example .env       # ajustar si es necesario (no commitear .env)
venv/bin/python manage.py migrate
venv/bin/python manage.py generar_datos_demo
venv/bin/python manage.py runserver
venv/bin/python manage.py test Menu.tests.test_environment_isolation
```

Notas:

- `REQUIRE_POSTGRES=True` en `.env` → evita el *fallback* silencioso a SQLite.
- `DB_SSL_REQUIRE=False` → no exige SSL contra `localhost` (se resuelve automáticamente).
- Alineación opcional de Python: `runtime.txt` (`python-3.11.9`) y `vercel.json`
  (`runtime: python3.11`) usan **Python 3.11**. Usa 3.11 también en local.
- Los datos persisten en el volumen nombrado `mainch_pgdata`.

---

## 3. Configuración inicial en Supabase (BD de Staging separada)

1. Crear un **proyecto Supabase nuevo** dedicado a staging (nunca reutilizar el de producción).
2. Copiar las **2 connection strings** — no son intercambiables:

| Cadena | Puerto | Dónde va | Uso |
|---|---|---|---|
| **Transaction Pooler** | `:6543` | Vercel `DATABASE_URL` (scope *Preview*) | Runtime serverless (lambdas) |
| **Session / Direct Connection** | `:5432` | Secreto `STAGING_DATABASE_URL` en GitHub Actions | Migraciones DDL (`CREATE`/`ALTER TABLE`) |

> El pooler transaccional `:6543` (PgBouncer) **rompe las migraciones**. Los
> workflows `migrate-staging.yml` y `migrate-production.yml` validan el puerto y
> **fallan** si detectan `:6543`.

---

## 4. Configuración crítica en Vercel (evitar contaminación de producción)

Checklist obligatorio:

- [ ] Mover **todas** las variables de producción existentes (`DATABASE_URL`,
      `SECRET_KEY`, `SUPABASE_*`, `CHATBOT_MENU_REFRESH_URL`, `UBER_EATS_*`) para que
      tengan scope **solo `Production`** (desmarcar `Preview` y `Development`).
- [ ] Añadir las variables de staging (base: `.env.staging.example`) con scope
      **solo `Preview`**:
      - `SECRET_KEY` **única** y distinta a producción.
      - `DATABASE_URL` = pooler transaction `:6543` del Supabase de staging.
      - `UBER_EATS_SANDBOX=True`.
      - `CHATBOT_MENU_REFRESH_URL` **vacío** (si no, staging invalida la caché del chatbot real).
      - `SUPABASE_*` de un proyecto dedicado o **vacío**.
- [ ] (Opcional) Asignar el dominio `staging.pos.mainch.cl` a la rama `staging` en
      *Settings → Domains*.
- [ ] Activar **Vercel Deployment Protection** en *Preview* para que usuarios
      externos no accedan a staging.
- [ ] Mantener `AUTO_MIGRATE_ON_BOOT` sin definir o en `False`.

---

## 5. Configuración en GitHub (Secrets, Environments y protección de ramas)

1. Crear la rama `staging` desde `main` — **solo después** de separar las variables
   de Vercel *Preview* (paso 4).
2. Configurar GitHub *Environments*:

| Environment | Secret | Puerto |
|---|---|---|
| `staging` | `STAGING_DATABASE_URL` (+ opcional `STAGING_SECRET_KEY`) | `:5432` |
| `production` | `PROD_DATABASE_URL` (+ opcional `PROD_SECRET_KEY`) | `:5432` |

   En `production`, activar **Required Reviewers** si el plan lo permite.
3. Proteger la rama `main` (*Settings → Branches*):
   - Bloquear push directo.
   - Exigir Pull Request.
   - Exigir el status check `CI (PostgreSQL 16)`.

Workflows en `.github/workflows/`:

- `ci-postgres.yml` — CI (PostgreSQL 16): `check`, `makemigrations --check`, `migrate`, tests.
- `migrate-staging.yml` — **automático** en push a `staging` (más `workflow_dispatch`).
- `migrate-production.yml` — **manual** (`workflow_dispatch`) sobre `main`; exige
  escribir `migrate-production` como confirmación y valida rama `main` + puerto `:5432`.

---

## 6. Flujo diario y regla de migraciones seguras

```
feat/*  →  pruebas locales en Postgres  →  PR a staging (corre CI PostgreSQL 16)
        →  merge a staging (Vercel despliega Preview + GitHub migra BD staging)
        →  pruebas manuales en staging   →  PR staging → main
        →  merge a main                  →  ejecutar "Migrate Production DB (Manual)"
                                            si hay migraciones nuevas
```

**Regla expand-and-contract:** toda migración debe ser *backward-compatible*.
Añadir columnas `null=True` o con `default` **antes** de eliminar las antiguas,
porque Vercel despliega de forma concurrente con las migraciones (siempre habrá
instancias con el código anterior y con el nuevo a la vez).

---

## 7. Sanitización si alguna vez copias un backup de producción a staging

```bash
python manage.py sanitizar_entorno_pruebas --dry-run   # inspección
python manage.py sanitizar_entorno_pruebas --confirm   # mutación real
```

Qué protege:

- **Bloquea** la ejecución si `APP_ENV=production` (ni siquiera en `--dry-run`).
- Limpia `credenciales_cifradas` y desactiva `IntegracionUberEats` (Uber Eats).
- Limpia `credenciales_cifradas` y desactiva `permite_delivery` en
  `ConfiguracionRestaurante` (API keys de PedidosYa / Rappi / webhooks).
- **Rota** `Restaurante.api_key_delivery` a una clave aleatoria nueva por tenant.
