# 0027 — the GUC cache is distrusted after a revert, not keyed on savepoints

- **Status:** accepted
- **Date:** 2026-10-03
- **Affects:** `guitars.tenancy.guc` (`_fingerprint`, `_distrust`, `_reverts_a_set`)

## Context

The tenant policy reads `tenant.*` session settings that the execute wrapper publishes with `set_config(..., true)`, and the publisher caches what it last sent. Through 2.11.0 the cache key included `connection.savepoint_ids`, so the first statement inside every savepoint and the `RELEASE` that closed it each republished. `update()` wraps its own `atomic()`, so N calls inside one transaction cost about 2N extra round trips. Dropping the savepoint ids from the key was the obvious fix, and it exposed a worse problem: the cache stored the *desired* state, while a `SET LOCAL` is undone by anything that ends a transaction or a savepoint. A cache that believes a value the database no longer holds leaves the previous tenant live, which fails **open**.

## Decision

The key is only whether a transaction is open, plus the transaction marker. The cache is **distrusted** after any statement that begins `ROLLBACK`, `ABORT`, `COMMIT` or `END` (`... PREPARED` excluded), and after a multi-statement string containing one. Driver objects (`psycopg.sql`, `t'...'`) are rendered to be read, and one that cannot be is distrusted (2.23.1). Under `set_autocommit(False)`, or after a raw `BEGIN` outside `atomic()`, the cache is neither read nor written: `connection.commit()` and `rollback()` send no statement, and an entry written there would be trusted again once autocommit is back on (2.23.1). Nor is it in psycopg 3's pipeline mode, where a failure seen later undoes a publish sent before it (2.23.2). A lone `SET TRANSACTION` publishes nothing: PostgreSQL refuses it after any query. Nor does a lone `BEGIN` or `ROLLBACK` in a pipeline: an aborted transaction refuses the publish, and the `ROLLBACK` with it. psycopg2 opens no new transaction after a raw `COMMIT`, which loses a `SET LOCAL` at once, so the driver is reset when the statement that ended it is seen (2.23.1). Every republish clears every dimension ever published on the connection, not only the last frame's. The matcher is a linear scanner (`_reverts_a_set`), not a regex.

## Why

- **Why not keep the savepoint ids?** A push or release reverts no `SET LOCAL`, so the key paid for events that change nothing.
- **Why distrust rather than track?** The ways a setting disappears are not all visible to Django: `transaction.savepoint_rollback()`, raw SQL, `ROLLBACK AND CHAIN`. Reading the statement stream catches every revert sent as a statement, whichever path sent it; mirroring Django's state sees only the ones it routes. `connection.commit()` and `rollback()` send none, so nothing is cached where they can end the transaction. A pooled connection checked out again sends no statement at all, so the stream cannot see that either; it is covered instead by each republish clearing every dimension ever published, not only the last frame's.
- **Why a scanner?** An earlier regex hung on a statement with about 50 block comments. The scan is linear and has a regression test.
- **Strongest objection.** Distrust is conservative: a false positive costs one republish. A false negative fails open, so a new revert shape must add a test before it adds code.

## Consequences

**Accepted costs.** Every statement republishes under `set_autocommit(False)`, a raw `BEGIN` or in a pipeline. The scanner must be kept in step with PostgreSQL's transaction-ending syntax.

**Reversibility.** Restoring the savepoint ids in the key is a one-line change that costs the round trips back; nothing stored depends on it. Do not remove the distrust: it is what keeps the key from failing open.

## Related

- [Tenancy](../tenancy.md) · CHANGELOG 2.11.1
