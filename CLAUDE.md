# CLAUDE.md

This file guides Claude Code (claude.ai/code) when working in this repository.

## What this is

益康 WMS (Yikang Warehouse Management System) — a **small** warehouse management
system for Cummins engine parts. Full-stack:

- **Frontend**: React 18 + TypeScript + Vite, shadcn/ui (Radix), Tailwind,
  Zustand (state), TanStack Query (server state), React Router. Lives in `src/`.
- **Backend**: FastAPI (Python 3.13) + SQLAlchemy 2.x. Lives in `src/Backend/app/`.
- **DB**: SQLite for local dev (`益康wms.db`), MySQL (aliyun RDS) in production.
- **AI**: a lightweight in-process RAG + optional Dify Cloud chat with live
  inventory-context injection (see "AI / RAG" below).

UI text and many code comments are in Chinese; keep that convention.

## Running it

```bash
# Install
npm install                 # or: bun install  (both lockfiles exist — see note)
bash setup.sh               # creates .venv and installs requirements.txt

# Dev (both servers)
bash start_dev.sh           # backend :8001 + frontend :8080

# Backend only
bash start_backend.sh       # uvicorn app.main:app on 127.0.0.1:8001
                            # NOTE: PYTHONPATH=src/Backend, entrypoint app.main:app

# Frontend only
npm run dev                 # Vite on :8080

# Build / quality
npm run build               # tsc && vite build
npm run lint                # eslint, max-warnings 0
npm run type-check          # tsc --noEmit
npm run format              # prettier
```

Backend tests use the files in `tests/` (pytest); run from repo root with the
backend venv active, e.g. `PYTHONPATH=src/Backend pytest tests/`.

## Important: which backend entrypoint?

There are **two** FastAPI apps. Only one is real:

- ✅ `src/Backend/app/main.py` — the actual application (auth, products,
  inventory, AI, etc.). This is what `start_backend.sh` runs.
- ⚠️ `main.py` (repo root) — a leftover mock/stub (returns fake products,
  `allow_origins=["*"]`). Do **not** build on it; prefer removing it.

## Backend architecture (`src/Backend/app/`)

Layered, conventional FastAPI layout:

- `api/v1/` — routers, one per domain (auth, products, inventory, sales,
  shipments, waves, dashboard, ai, …). Registered under `/api/v1`.
- `crud/` — DB access objects extending `crud/base.py` (`CRUDBase`).
- `models/` — SQLAlchemy ORM models (tables).
- `schemas/` — Pydantic request/response models.
- `services/` — business logic (AI, Dify, RAG, inventory analysis, reports…).
- `core/` — `config.py` (pydantic-settings), `database.py`, `security.py`
  (bcrypt + JWT), `dependencies.py` (auth/RBAC deps), `scheduler.py`, websocket.

### Auth & roles

- JWT (HS256) via `core/security.py`; `sub` = user id (string), `ver` = 2;
  resolve with `user_id_from_access_token`, never by username.
- Roles: `admin` > `manager` / `tester` > `staff`. Enforce with the deps in
  `core/dependencies.py`: `require_admin`, `require_manager_or_above`,
  `require_staff_or_above`. **Always add an auth dependency to read endpoints
  too** — several `GET` list routes currently have none.
- Self-service profile edits must use `UserProfileUpdate` (role-safe), never
  `UserUpdate` (which exposes `role`/`is_superuser`).
- New accounts need admin approval: public `POST /auth/register` creates a
  pending (inactive) `staff` account and notifies active admins (an
  `approval`/`user` notification, at most one unread per admin). Admins list
  pending accounts with `GET /users/?is_active=false`, approve with
  `POST /users/{id}/approve` (optional `role`), reject with
  `POST /users/{id}/reject` (deletes the account, freeing its username/email),
  and create active accounts directly with `POST /users/`. Shared logic lives in
  `services/account_service.py`. Pending and disabled share `is_active=False` —
  there is no status column (production only gets `create_all`, which never
  adds columns). `reject` only deletes a real pending registration: it refuses
  (409) non-`staff`, avatar-bearing or referenced accounts (rows in any table
  with a FK to `users.id`, checked before the delete because SQLite never
  enforces FKs). `User` sets `sqlite_autoincrement` so a rejected account's id
  is never handed to the next registrant (a still-valid JWT would follow it);
  rebuild an existing SQLite dev DB to get it (startup logs a warning while the
  `users` table lacks `AUTOINCREMENT`). `UserRegister.email` is a `str`
  validated via `normalize_email` so the error message is Chinese, not
  `EmailStr`'s English sentence. On a fresh database create the
  first admin with `scripts/create_admin.py` (password from `ADMIN_PASSWORD`
  or a prompt, never argv).

### Data model conventions

- `Product` price fields are **`price`** and **`cost`** (there is no
  `cost_price`/`selling_price` — code referencing those is a bug).
- New MySQL-bound `String` columns **must** specify a length (`String(200)`),
  or MySQL DDL fails. SQLite ignores the length, so test on MySQL too.
- `models/__init__.py` / `main.py` import models so `Base.metadata.create_all`
  sees them. Add new models to that import set.

## AI / RAG

This is a small WMS — AI is a convenience layer, not the core. Three pieces:

1. `services/rag/` + `services/rag_service.py` — a small, dependency-free RAG
   pipeline written to be read: `chunking.py` (docs → chunks) →
   `embeddings.py` (pure-Python TF-IDF by default; optional OpenAI-format
   embeddings) → `vector_store.py` (in-memory cosine search with a relevance
   threshold) → `engine.py` (retrieve → build prompt → optional LLM answer).
   Knowledge = `app/data/rag/warehouse_knowledge.json` (hand-written entries)
   + `app/data/rag/docs/*.md|*.txt` (auto-chunked). Unrelated questions return
   **no** sources by design. Endpoints: `POST /ai/rag/query`,
   `GET /ai/rag/status`, `POST /ai/rag/reindex` (manager+). `/ai/chat` injects
   retrieved chunks into the Dify context. RAG settings (`RAG_EMBEDDING`,
   `RAG_GENERATE`, `RAG_MIN_SCORE`, `OPENAI_BASE_URL`, …) must be read through
   `rag/config.py:rag_setting` (env var first, then `.env` via settings) — plain
   `os.getenv` does not see `.env`. Walkthrough: `scripts/rag_demo.py`,
   `Documents/docs/RAG学习指南.md`.
2. `services/inventory_analyzer.py` — turns live DB state into a text context
   string (`query_by_intent`) injected into AI chats. This is the most useful
   AI input for a WMS (answers come from the DB, not documents).
3. `services/dify_service.py` — optional Dify Cloud chat (`/ai/chat`). Requires
   `DIFY_API_KEY`. `services/ai_service.py` is a direct-OpenAI fallback.

`chromadb` and `langchain` are listed in `requirements.txt` but **not used** —
the in-memory store above is enough at this scale (swap `vector_store.py` if
the knowledge base ever reaches tens of thousands of chunks).

## Configuration

- Backend config: `core/config.py` reads `.env` (gitignored). Required:
  `DATABASE_URL`, `SECRET_KEY`. Optional: `OPENAI_API_KEY`, `DIFY_API_KEY`,
  `AMAP_KEY`. Template: `.env.production.example`.
- Frontend: `VITE_*` vars (`VITE_API_URL`, `VITE_WS_URL`, …).
- The JWT is stored in `localStorage` (`access_token`) by `src/services/api.ts`.

## Conventions & gotchas

- Frontend API responses are snake_case DTOs mapped to camelCase in
  `src/services/api.ts` — keep that mapping in sync with backend schemas.
- Do not commit `*.db` files or the `dify-deploy/` Docker stack (large; should
  be external). Add `*.db` to `.gitignore`.
- Backend logs with `print()`; prefer the `logging` module for new code.
- `AGENTS.md` is a generic sample (mentions pnpm/turbo) and does **not** reflect
  this project — ignore it; this file is authoritative.
