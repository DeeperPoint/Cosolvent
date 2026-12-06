# How to Use Cosolvent

Cosolvent is a **config-driven, headless marketplace engine**. You describe a marketplace
in a single `marketplace.yaml` (participant types, profile fields, discovery rules), and
the compiler turns it into a working backend (FastAPI + Postgres/pgvector). This guide
takes you from zero to a running marketplace API.

> Two ways to get a `marketplace.yaml`:
> 1. **Author it** — interactive wizard, or hand-write/edit the YAML.
> 2. **Generate it from documents** — via the companion **CommonContext** repo (see
>    [Build from documents](#5-build-a-marketplace-from-documents) below and
>    `../CommonContext/HOW-TO-USE.md`).

---

## 1. Prerequisites

- **Python 3.11 or newer**, **Docker** (for the running stack), and a bash environment
  (Linux, macOS or WSL) for the Makefile.
- An **OpenRouter API key** (Claude is used to generate/enrich configs). Put it in
  `Cosolvent/.env`:
  ```
  OPENROUTER_API_KEY=sk-or-...
  # the OpenRouter key also powers embeddings for the Q&A knowledge library
  # (openai/text-embedding-3-small, 1536-dim). A direct OpenAI key is optional: CommonContext
  # uses it only as a fallback, but if it is set, the Cosolvent runtime uses it for
  # embeddings by default.
  # OPENAI_API_KEY=sk-...
  ```

Install backend deps:
```bash
cd Cosolvent
make install            # creates backend/.venv and installs everything
```

---

## 2. The pipeline at a glance

```
marketplace.yaml ──► compile ──► app/generated/*.py (routes, enums, policy) + OpenAPI + migration
       │                                   │
   (author or generate)                    ▼
                                   make up ──► live API at http://localhost:18000
```

Everything is driven by `marketplace.yaml`. Change it → recompile → restart.

---

## 3. Quick start (existing config)

> **Before `make up`:** `docker-compose.override.yml` is specific to one machine. Docker
> Compose applies it automatically, so check it and remove whatever does not apply to yours.

```bash
cd Cosolvent

# a fresh clone has no marketplace.yaml (it is not in git), so start from the example
[ -f marketplace.yaml ] || cp marketplace.example.yaml marketplace.yaml

make validate-config   # validates marketplace.example.yaml only
make compile           # generate backend artifacts from marketplace.yaml
make up                # start the full stack: Postgres, Redis, MinIO, API, worker, setup panel
make wait-api          # wait until the API is healthy
```

Then open:
- API health: `http://localhost:18000/api/health`
- Swagger docs: `http://localhost:18000/docs`
- Onboarding UI: `http://localhost:18080/onboarding`

Stop / reset:
```bash
make down              # stop the stack
make reset             # stop AND drop the database volume (clean slate)
```

---

## 4. Author a marketplace

### Option A — interactive wizard
```bash
make wizard            # 7-step Q&A, writes marketplace.yaml
```

### Option B — generate from a domain schema (Claude)
```bash
# from a CommonContext domain schema → marketplace.yaml
make gen-config SCHEMA=../../CommonContext/schemas/machinery_trade_schema.yaml
#   override the output file:  GEN_OUT=../marketplace.machinery.yaml
#   override the model:        MODEL=anthropic/claude-sonnet-4.6
```

### Option C — hand-edit
Edit `marketplace.yaml` directly, then validate that file and compile it
(`make validate-config` checks only the example file):
```bash
(cd backend && .venv/bin/python -m cli validate ../marketplace.yaml)
make compile
```

---

## 5. Build a marketplace from documents

This is the end-to-end path that uses **both repos**: it turns the reference documents
in `CommonContext/inputs/` into a schema, a `marketplace.yaml`, a compiled backend, and
(optionally) a Q&A knowledge library — in one command.

```bash
cd Cosolvent
make build-from-docs           # optional: MODEL=anthropic/claude-sonnet-4.6
```

It needs `CommonContext/.venv` (see `../CommonContext/HOW-TO-USE.md`) and
`OPENROUTER_API_KEY`.

What it does:
1. **CommonContext**: convert the PDF, HTML, CSV and XLSX files in `inputs/` → Markdown,
   fold them into its persistent `wiki/` (if `wiki/CONVENTIONS.md` exists), then synthesize
   one domain schema (`CommonContext/schemas/generated_schema.yaml`).
2. **CommonContext**: embed the documents and all wiki pages → `generated_refs.jsonl`
   (using the same OpenRouter key — `openai/text-embedding-3-small`, 1536-dim).
3. **Cosolvent**: generate `marketplace.yaml` from that schema.
4. **Cosolvent**: compile the backend.
5. **Cosolvent**: load the knowledge library into `reference_library` *(if generated and
   the stack is running)*.

> The schema comes from **`CommonContext/inputs/`**, but the knowledge library also includes
> every content page in `CommonContext/wiki/`, which persists between builds. For a
> machinery marketplace, keep only machinery documents in `inputs/`, and move wiki pages
> from other verticals aside. See `../CommonContext/HOW-TO-USE.md`.

To serve the freshly built marketplace (`reset` wipes the database, so the knowledge
library has to be loaded again):
```bash
make reset && make up && make wait-api
make load-knowledge
```

Or run the whole sequence in the right order with one command, which also **wipes the
database**:
```bash
make live-from-docs            # optional: MODEL=anthropic/claude-sonnet-4.6
```

---

## 6. Switch verticals (e.g. grain → machinery)

```bash
cd Cosolvent
make gen-config SCHEMA=../../CommonContext/schemas/machinery_trade_schema.yaml   # overwrites marketplace.yaml
make compile
make reset && make up && make wait-api      # reset drops the old DB (schemas differ)
```

---

## 7. Verify every API works

The stack ships an OpenAPI-driven smoke test that hits every documented endpoint and
flags any server error (5xx):

```bash
# with the stack running:
cd backend && .venv/bin/python scripts/api_smoke.py --base-url http://localhost:18000
```
A healthy result shows `"5xx": 0, "failures": []`. (4xx on auth-gated routes is expected
when no users are seeded.)

---

## 8. Frontend (bring your own)

Cosolvent does not generate a frontend. Build one against the live API description at
`http://localhost:18000/openapi.json` (the compiled
`backend/openapi/generated_openapi.json` does not include every router). For a frontend
origin other than `http://localhost:3000`, change `CORS_ORIGINS` in `docker-compose.yml`.

---

## 9. Common commands

| Command | What it does |
|---|---|
| `make install` | Set up `backend/.venv` |
| `make validate-config` | Validate `marketplace.example.yaml` (for your own file, see Option C above) |
| `make wizard` | Interactive config builder |
| `make gen-config SCHEMA=...` | Generate `marketplace.yaml` from a schema (Claude) |
| `make build-from-docs` | Full build from `CommonContext/inputs/` (schema → marketplace → compile → knowledge) |
| `make live-from-docs` | Build from documents, then **wipe** the database, start the stack and load knowledge |
| `make load-knowledge` | Reload the knowledge export into the running stack |
| `make compile` | Generate backend artifacts from `marketplace.yaml` |
| `make compile-check` | Check generated artifacts match `marketplace.yaml` |
| `make up` / `make down` / `make reset` | Start / stop / wipe the stack |
| `make wait-api` | Block until the API is healthy |
| `make bootstrap-admin ADMIN_PASSWORD=...` | Create the first admin user (`ADMIN_EMAIL` defaults to `admin@example.com`) |
| `python -m cli bootstrap-demo ...` | Stand up a demo: admin, references, population, routes, showcase (see below) |
| `make logs-api` | Tail API logs |
| `make unit` | Run backend unit tests |

To load a synthetic population (watermark-checked), see `docs/population-ingest.md` and
`docs/operations-runbook.md`.

### Stand up a demo in one command

A demo needs an admin, its reference library, a synthetic population, its routes and the
precomputed showcase, in that order. `bootstrap-demo` runs all of it; everything specific
to the market comes in as files:

```bash
cd backend
export DEMO_MODE=showcase                       # bootstrap-demo refuses DEMO_MODE=off
export BOOTSTRAP_ADMIN_PASSWORD='...'           # never on the command line
.venv/bin/python -m cli bootstrap-demo \
  --config ../marketplace.yaml \
  --admin-email demo-admin@example.com \
  --references knowledge/export.jsonl \
  --population population-signed.json \
  --routes routes/
```

- `--routes` takes one JSON file or a directory of them, each the same body as
  `POST /api/admin/escape-hatches` (`gate_name`, `condition`, `rationale`,
  `granting_authority`, `edition`, `evidence_status`, `requires`). A route already active
  for the same rule with the same rationale isn't added twice, and an existing admin is
  left alone, so re-running is safe.
- Add `--dry-run` to see the plan first, `--json` for machine-readable results.
- It is `provision-twin` in demo mode; `provision-twin` takes the same `--admin-email` and
  `--routes` flags for any deployment.
- A population's `--mode` must match the deployment: a demo loads only watermarked
  synthetic records, production only real ones (`load-population` checks the same).

---

## 10. How the pieces relate

- **`marketplace.yaml`** — the single source of truth for the marketplace. Compiled into
  `backend/app/generated/`.
- **CommonContext** — the companion content/curation repo. It turns reference documents
  into (a) the **domain schema** that feeds `marketplace.yaml`, and (b) the **knowledge
  library** that feeds the runtime Q&A `reference_library`. See
  `../CommonContext/HOW-TO-USE.md`.

```
CommonContext docs ─► schema ─► marketplace.yaml ─► compile ─► Cosolvent APIs
                  └─► embeddings ─► reference_library ─► Q&A endpoint
```
