# NexusAI — rules for coding agents

Enterprise RAG + agent platform (FastAPI, async SQLAlchemy, Postgres, Qdrant, Redis, Celery). Python 3.11.
The plan is `docs/execution-plan.md`; every ticket is a GitHub Issue whose title starts with its ID.

## Gates (run all of them, in the repo root)

```
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy
.venv/bin/pytest -q -p no:cacheprovider -m "not integration"
```

Use the `.venv/bin/...` tools directly, not `uv run` (the sandbox blocks uv's cache). Integration tests
need Postgres/Qdrant and are run by the reviewer, not inside the sandbox.

## Non-negotiable rules

- **Tenant isolation.** Every tenant table subclasses `TenantModel` (has `org_id`). Read and write tenant
  rows only through a `TenantRepository` subclass built with the caller's `org_id`
  (`src/nexusai/db/repositories/base.py`). Never filter by an `org_id` taken from a request body.
- **Identity comes from the token only.** Use `PrincipalDep` (`src/nexusai/api/deps.py`); request bodies
  never carry `org_id`, `user_id`, roles or permissions.
- **Not yours → 404, not 403.** A resource from another org or another user is reported as not found,
  so its existence is not revealed.
- **Document authorization lives in Postgres** (ADR-0012). Retrieval is filtered by `RetrievalScope`
  built from `resolve_scope(...)`; never post-filter generated text instead.
- **Model output is untrusted.** Parse LLM output with Pydantic; on failure fall back or abstain, never
  crash and never let model text decide authorization.
- **No secrets or document content in logs.** Log exception types, IDs and counts, not payloads.
- **Tests never call real providers.** Use `nexusai.llm.fake.FakeLLM` and the fakes in
  `tests/integration/test_answer_service.py`. API tests follow `tests/api/test_answers.py`.
- **No new dependencies** unless the brief says so. No new Alembic migration unless the brief says so.
- Prompts live in versioned files under `prompts/<name>/vN.md`, loaded with `nexusai.llm.prompts.load_prompt`.

## Style

- Match the surrounding code: type hints everywhere (mypy strict-ish), small functions, docstrings that
  explain *why*, not *what*. Line length 100.
- Tests: one behaviour per test, descriptive names, no sleeps, no network. Prefer the real HTTP stack
  (`httpx.ASGITransport`) plus the real test database fixtures over mocks of our own code.

## Git

Do not run `git add`, `git commit`, `git push`, or create branches. Leave changes uncommitted; the
reviewer commits.
