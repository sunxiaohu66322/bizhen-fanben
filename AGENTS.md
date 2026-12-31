# Repository Guidelines

## Project Structure & Module Organization

`Novel-RAG` is a Python 3.11 FastAPI service for the novel-writing RAG ingestion and retrieval pipeline. Application code lives in `app/`: `api/` for routes, `clients/` for LLM/Ollama adapters, `db/` for PostgreSQL and Qdrant, `services/` for pipeline stages, `prompts/` for versioned prompts, and `utils/` for EPUB conversion and text handling.

Maintain all PostgreSQL create statements in `./sql/` (for example `sql/03_scenes.sql`) and mirror applied changes in `migrations/`. Qdrant collection layout is defined by `app/db/qdrant.py` and the public fixture under `sql/fixtures/public-books/`. `tests/unit/`, `tests/integration/`, `tests/fixtures/`, and `tests/real/` mirror the application domains; local generated books and converted files belong under `data/`. Current PRDs live in `docs/prd/` (archived versions under `docs/prd/archive/`), retrieval baselines live in `reports/`, and installable agent skills live in `skills/`.

The stdio MCP surface lives in `app/mcp_server.py` and must stay aligned with the HTTP `/assemble` flow: both call `WritingReferenceService` and share `app/mcp_guide.py` / `skills/novel-rag-writing/SKILL.md`.

### Adaptive Reading (V3) — `ar_*` subsystem

The adaptive reading stack coexists with the legacy longform pipeline and must not modify legacy tables, legacy exports, or legacy API contracts:

- Modules: `app/services/adaptive/` (`modes`, `preprocess`, `sampling`, `style`, `plot`, `outline_range`, `characters`, `content_index`, `store`, `locator`, `repair`, `consistency`, `export_pkg`, `legacy_reuse`, `runner`, `llm`, `schema`); prompts in `app/prompts/adaptive/` (`v1.py`, `library.py`); routes in `app/api/routes/adaptive.py`; CLI in `app/cli/novelctl.py`; dashboard page `dashboard/adaptive.html` served at `/adaptive`.
- Schema: `migrations/014_adaptive_reading.sql` + `migrations/015_adaptive_legacy_import.sql` (only add `ar_*` tables; idempotent bootstrap via `app.services.adaptive.schema.ensure_schema`; `compose.yaml` mounts `./migrations` into both `migrate` and `app`). Never edit legacy tables from adaptive code.
- Reading modes: `adaptive_fast` (default), `balanced`, `exhaustive` (reuses the legacy full-read pipeline). Sampling conclusions must never claim `scope.kind=full-book`; evidence locations must be computed programmatically, never trusted from LLM output. The only allowed non-legacy-pipeline `full-book` export path is verified legacy reuse with a real full-read coverage record (`adaptiveMeta.scopeKind="legacy-imported"` + `legacyVerified=true` + `legacyFullReadVerified=true`, derived from legacy progress/outline coverage); manifest hash alone or evidence existence alone is never sufficient. Export selects only current-snapshot effective assets (non-legacy wins over legacy, characters deduped by name, chapter outlines by chapter number, methods prefer complete non-legacy set).
- Asset model: stable `asset_id` + append-only `revision` (PK `(asset_id, revision)`), optimistic-lock patches, dependency status `fresh/stale/repaired/ignored`, full audit trail in `ar_repair_history`. Never physically delete asset revisions.
- Legacy reuse: `app/services/adaptive/legacy_reuse.py` imports validated general assets from `data/converted/longform/run-*` into `ar_assets` (read-only on legacy files, idempotent per snapshot, never overwrites adaptive assets, scoped by current snapshot so source version changes relocate evidence and create new stable IDs; import never calls models so `skipped_model_calls=0` actual, with `estimated_model_calls_avoided` kept as a clearly-labelled estimate; records metrics in `ar_legacy_imports`). `STYLE_SAMPLE` reuses a verified legacy `style_profile` without model calls when `style_sampling.reuse_legacy_if_verified=true` (default), recording `actualSkippedModelCalls` in the task result. CLI: `novelctl legacy-report --book <id>` / `novelctl legacy-import --book <id> [--dry-run] [--json]`; API: `GET|POST /api/v1/books/{book_id}/adaptive/legacy-import`.
- Docs: `docs/ADAPTIVE_READING_SPEC.md`, `docs/TARGETED_REPAIR_SPEC.md`, `docs/MAINTENANCE_COMMANDS.md`, `docs/REPAIR_API_CONTRACT.md`, `docs/DATA_REVISION_POLICY.md`, `docs/maintenance-capabilities.json`, `docs/tasks/NOVEL-RAG-ADAPTIVE-READING-V3.md`, and handoff docs `docs/DEPLOYMENT_STATUS.md`, `docs/RUNTIME_VERIFICATION.md`, `docs/EXECUTION_BLOCKERS.md`, `docs/REMAINING_TASKS.md`, `docs/ACCEPTANCE_MATRIX.md`.
- Tests: `tests/test_adaptive_reading.py`, `tests/test_source_locator.py`, `tests/test_targeted_review.py`, `tests/test_dependency_repair.py`, `tests/test_incremental_export.py`, `tests/test_runner_pipeline.py`, `tests/test_legacy_reuse.py`, `tests/test_general_acceptance.py` — 56 unittest cases total (with `tests/adaptive_test_support.py` and `tests/fake_adaptive_store.py`; runnable locally with `PYTHONPATH=. python -m unittest ...` or via `pytest` inside the app container).
- Maintenance CLI: `python -m app.cli.novelctl --help` (exit codes: 0 ok, 1 error, 2 usage, 3 not found, 4 conflict; supports `--json`, `--dry-run` where applicable). See `docs/MAINTENANCE_COMMANDS.md` for the full command list.
- Deployment/runtime status: real container/DB/LLM/downstream verification is tracked in `docs/DEPLOYMENT_STATUS.md`, `docs/RUNTIME_VERIFICATION.md`, `docs/EXECUTION_BLOCKERS.md`, `docs/REMAINING_TASKS.md`, `docs/ACCEPTANCE_MATRIX.md`; do not claim those checks passed without updating these files with real output.

## Build, Test, and Development Commands

```powershell
uv sync
uv run python -m app.db.migrate migrations/001_init.sql
uv run python -m app.db.migrate migrations/002_tag_vocab_aliases.sql
uv run python -m app.db.migrate migrations/003_reference_evaluation.sql
uv run python -m app.db.migrate migrations/004_query_parsing_cache.sql
uv run python -m app.db.migrate migrations/005_scene_split_cache.sql
uv run python -m app.db.migrate migrations/006_scene_quality_screen.sql
uv run python -m app.db.migrate migrations/007_index_job_queue.sql
uv run python -m app.db.migrate migrations/014_adaptive_reading.sql
uv run python -m app.db.migrate migrations/015_adaptive_legacy_import.sql
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
uv run python -m app.mcp_server
uv run python -m app.cli.novelctl --help
uv run pytest tests/unit -q
uv run pytest tests/integration -q -m integration
uv run pytest tests/test_adaptive_reading.py tests/test_source_locator.py tests/test_targeted_review.py tests/test_dependency_repair.py tests/test_incremental_export.py tests/test_runner_pipeline.py tests/test_legacy_reuse.py tests/test_general_acceptance.py -q
uv run python -B -m tests.real.run_retrieval_baseline
```

Docker Compose (observation stack): `docker compose run --rm migrate` applies all migrations including 014 and 015; `docker compose restart app` is required after code changes because the app container runs without `--reload` (source is bind-mounted from `./app`, `./dashboard`; dependencies are unchanged so no image rebuild is required); CLI commands run via `docker compose exec app python -m app.cli.novelctl ...`. Back up the database (`pg_dump`) before running migrations.

`uv sync` installs dependencies, migration commands initialize the database, and `uvicorn` starts the API at `/api/v1` with health checking at `/health`. The local observation database is `novel_rag`; it contains the multi-book demo data (including the locally indexed 《百年孤独》) and is the default for the app, MCP and baseline scripts. Integration tests use the separate `novel_rag_test` database. Unit tests run without external services; integration tests require PostgreSQL, Qdrant, and fixtures.

## Coding Style & Naming Conventions

Use PEP 8 with 4-space indentation and descriptive snake_case names for Python modules, functions, and variables. Prefer SQLAlchemy Core over introducing ORM models. Keep FastAPI dependencies, service orchestration, and database access in their existing layers. Add type hints and Pydantic settings in `app/config.py` for environment values.

## Testing Guidelines

Add pytest tests under the matching `tests/unit` or `tests/integration` path, naming files `test_*.py`. Mark external-service tests with `@pytest.mark.integration`. Cover API contracts, adapters, and pipeline orchestration changes. Never send entire books or unbounded chapters to LLM or embedding services in tests; use synthetic micro novels or bounded excerpts. Retrieval baseline scripts under `tests/real/` may query the observation database, but must remain read-only with respect to books, scenes, token_map, and Qdrant points.

## Commit & Pull Request Guidelines

Commit each completed feature change, fix, or refactor as a focused Git commit. Use Conventional Commit format: `type(scope): summary`, for example `feat(indexer): add scene indexing` or `refactor(db): extract repository helpers`. Pull requests should state the behavioral change, affected pipeline stages, test results, and any required migration or `.env` change. Link related issues when applicable.

## Security & Configuration Tips

Copy `.env.example` to `.env` and provide local credentials; never commit `.env`, book contents, converted caches, or API keys. Run production migrations only after explicit confirmation; `--test` targets the isolated `novel_rag_test` database. Keep the release version aligned across `pyproject.toml`, `app/config.py`, and `.env.example` (currently `0.9.0`).
