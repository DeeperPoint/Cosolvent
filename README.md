<!-- Copyright © 2026 Mustafa Uzumeri. All rights reserved. -->

# Cosolvent — Headless Marketplace Engine

> **Where this fits.** Cosolvent is one part of the DeeperPoint toolkit. To build a market with it, start at
> [MarketForge](https://github.com/DeeperPoint/MarketForge#readme-ov-file): what to do, in what order,
> and why. This README carries Cosolvent's own detail.

An open-source, headless marketplace engine for launching marketplace platforms in thin markets. Includes a sponsor admin API and a browser setup panel; the participant-facing frontend and any admin screens are yours to build — using AI or any stack you choose.

## The Problem

Most marketplace platforms assume thick markets — many buyers, many sellers, frequent transactions. Thin markets are different:

- the right participants exist, but finding each other is hard,
- trust signals are scattered and unverifiable,
- onboarding is inconsistent across participant types,
- every transaction is high-stakes and structurally complex,
- teams spend months wiring basic flows before learning if the market works.

Cosolvent shortens that path. You should be able to go from idea to a usable, policy-aware marketplace runtime in days, not quarters.

## What Cosolvent Provides Today

Cosolvent is a Python/FastAPI backend with working implementations of core marketplace infrastructure:

| Module | Capability |
|---|---|
| **YAML Compiler** | Deterministic config → artifacts pipeline with drift detection, managed output zones, spec hashing |
| **Dynamic Profiles** | Runtime Pydantic models generated from marketplace config; completeness calculation |
| **Three-Tier Visibility** | `public` / `protected` / `private` per field, enforcement by viewer context |
| **Participant Roles** | Supply, demand, facilitator — config-driven participant types |
| **AI Onboarding** | LLM field extraction from a participant's own description, submitted as text + profile summary generation |
| **Semantic Search** | pgvector cosine-distance search with metadata filtering, hybrid and RAG modes |
| **Admin Oversight** | Admin API: dashboard statistics, user management, application approval, LLM/prompt management, FAQ, market analytics |
| **Communication** | Conversations with lifecycle management, messaging, WebSocket, asset sharing |
| **Permissions** | Config-driven permission checks, conversation initiation rights, onboarding gates |
| **Document Processing** | Text chunking, embedding, indexing via background workers |
| **File Management** | S3 backend, public/private privacy, presigned URLs |
| **Deployment** | Docker Compose, Makefile, health checks, graceful shutdown, Redis-optional startup |
| **CLI & Setup UI** | 7-step wizard + browser-based setup panel with presets, validation, YAML preview |
| **Deals** | Versioned deal story, acknowledge/consent steps, facilitator slots, Deal Brief handoff, risk register, reminders |
| **Knowledge Q&A** | Cited answers from a curated reference library (hybrid vector + full-text), gap logging, alternative-compliance routes |
| **Match Scoring** | Config-driven weighted dimensions and hard gates; suggested matches |
| **Digital Twin Support** | Watermarked synthetic population ingest, demo modes, precomputed showcase, activity record |
| **Access Control** | Scoped API keys, login rate limiting and audit trail |
| **Reputation & Analytics** | Deal ratings, reputation summary, market overview and match density |
| **Config Generation** | `configgen`: CommonContext domain schema → `marketplace.yaml` |

## Where AI Helps

AI is useful when it reduces operator and user effort:

- better profile understanding through extraction from participants' own words,
- better retrieval and discovery through semantic search,
- faster onboarding through automated field population,
- clearer communication support through prompt-managed interactions.

AI is not a replacement for business rules. Market logic comes from explicit configuration and deterministic generation.

## Scope and Vertical Boundaries

Cosolvent provides the foundational matching engine for thin markets, but it is strictly unopinionated about the specific business conducted over it. It deliberately defers domain-specific execution to **market vertical customizations**.

**What Cosolvent Handles:**
- AI field extraction and reference-document indexing
- Semantic vector matching
- Multilateral deal architecture
- Baseline role and permission framing

**What it Defers (The Proprietary/Vertical Layer):**
- **Frontend Interfaces:** All user-facing web, mobile, and conversational UIs.
- **Domain Ontology:** The specific rules and criteria (defined by the sponsor in `marketplace.yaml`).
- **Trust & Verification:** Validating credentials, mediating disputes, and ensuring real-world safety.
- **Business Add-Ons:** Payments, escrow, monetization engines, synthetic population generation (ClientSynth), and physical logistics. Cosolvent loads and runs a digital twin; it does not generate the population.

This functional boundary keeps the open-source Cosolvent engine lightweight, generalizable, and scalable, while the market sponsor retains total ownership and liability over their market's UX and revenue generation.

## Architecture

```
marketplace.yaml
       │
       ▼
  YAML Compiler (deterministic)
       │
       ├── Generated schemas, routes, migrations
       ├── Managed output zones
       └── Spec hash + drift detection

  backend/
  ├── cli/              Wizard, validate, compile, population tools
  ├── configgen/        Domain schema → marketplace.yaml
  ├── alembic/          Database migrations
  └── app/
      ├── compiler/     Config → artifact pipeline
      ├── core/         Database, settings, dependencies
      ├── engine/       Schema engine, visibility engine, permission engine
      ├── modules/
      │   ├── activity/       Activity feed & audit trail
      │   ├── admin/          Dashboard data & oversight
      │   ├── ai/             LLM client, providers, RAG, vectors
      │   ├── analytics/      Market reporting
      │   ├── auth/           Authentication & API keys
      │   ├── communication/  Messaging & WebSocket
      │   ├── deals/          Deal progression
      │   ├── discovery/      Search & matching
      │   ├── files/          S3 file management
      │   ├── knowledge/      Reference library Q&A
      │   ├── notifications/  Notification plumbing
      │   ├── population/     Synthetic population ingest
      │   ├── profiles/       Profile CRUD, schemas, AI extraction
      │   ├── reputation/     Deal ratings
      │   ├── setup/          Onboarding wizard & setup panel
      │   └── showcase/       Precomputed demo reads
      └── workers/      Background job processing (ARQ)
```

## Quick Start

```bash
git clone https://github.com/DeeperPoint/Cosolvent.git
cd Cosolvent
cp .env.example .env
make install       # creates backend/.venv; compile and wait-api need it
make setup-up
make onboarding
```

Open: `http://localhost:18080/onboarding`

Then generate and run:

> **Before `make up`:** `docker-compose.override.yml` is specific to one machine. Docker Compose applies it automatically, so check it and remove whatever does not apply to yours.

```bash
make compile
make up
make wait-api
```

API docs: `http://localhost:18000/docs`

## Daily Workflow

1. Open onboarding UI.
2. Update setup decisions.
3. Validate setup.
4. Generate artifacts.
5. Run tests.

Recommended checks:

```bash
make lint
make unit
make compile-check
```

## Generated Artifacts

Generated code and OpenAPI files are local build outputs and should not be hand-edited. Regenerate from config and compiler changes. Compiler-written Alembic migrations (`backend/alembic/versions/auto_marketplace_*.py`) are history: commit them and do not delete old ones.

## Roadmap

See [`Cosolvent-ROADMAP.md`](Cosolvent-ROADMAP.md) for the original roadmap (early 2026). Much of it has since been built (deals and the Deal Brief, the reference library, synthetic population loading) and some open decisions are settled, so read it as a design record, not a status report.

## Related Projects

| Project | Description |
|---|---|
| [MarketForge](https://github.com/DeeperPoint/MarketForge) | The map and the method for taking a market from its knowledge to a working digital twin |
| [CommonContext](https://github.com/DeeperPoint/CommonContext) | AI-curated reference library for domain knowledge |
| [ClientSynth](https://github.com/DeeperPoint/ClientSynth) | Synthetic participant generation for testing and demos |

## Documentation

Start with `docs/README.md` for a quick map, [`HOW-TO-USE.md`](HOW-TO-USE.md) for the build pipeline, and `docs/operations-runbook.md` for running a twin.

## License

See [`LICENSE`](LICENSE).
