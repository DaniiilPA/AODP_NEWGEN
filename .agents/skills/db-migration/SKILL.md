---
name: db-migration
description: >-
  Safe Alembic migration generation and reversibility testing workflow for
  Albion Market Platform on Windows PowerShell. Use whenever creating,
  modifying, or verifying database models or Alembic migrations.
---

# Safe Alembic Migration Workflow

## Safety Guardrail

**NEVER** run migration generation or downgrade tests against a production or non-test database. The target URL MUST end with `_test` (e.g., `albion_db_test`).

## Steps (Windows PowerShell 5.1)

1. Ensure PostgreSQL is running and `albion_db_test` exists:
   ```powershell
   docker compose up -d postgres
   docker compose exec postgres psql -U postgres -d albion_db -c "CREATE DATABASE albion_db_test;"
   ```
   (Ignore "already exists" if created previously.)

2. Set the isolated Alembic URL in the current session:
   ```powershell
   $env:ALEMBIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgrespassword@localhost:5433/albion_db_test"
   ```

3. Generate a new revision after editing ORM models in `app/db/models/`:
   ```powershell
   alembic revision --autogenerate -m "describe_change"
   ```

4. **Manually inspect** the generated file under `alembic/versions/`:
   - Verify `location_id` columns are `sa.String(length=64)` (never `Integer`).
   - Verify `locations.name` is NOT `UNIQUE` (indexed instead).
   - Verify `items.albion_index` is nullable `sa.Integer()` with a unique index.
   - Verify `market_orders.item_id` has NO foreign key constraint to `items`.
   - Verify all `CHECK` constraints and indexes match `ARCHITECTURE.md`.
   - Verify `downgrade()` cleanly reverses every operation in `upgrade()`.

5. Test full reversibility against `albion_db_test`:
   ```powershell
   alembic upgrade head; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   alembic downgrade -1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   alembic upgrade head; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   ```

6. Run integration tests to confirm ORM models, constraints, and migrations agree:
   ```powershell
   pytest tests/integration -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   ```
