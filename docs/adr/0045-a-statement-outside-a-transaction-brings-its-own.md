# 0045 — behind a transaction pooler, a statement outside a transaction brings its own

- **Status:** accepted
- **Date:** 2026-12-30
- **Affects:** `GUITARS_TRANSACTION_POOLING`, `guitars.tenancy.guc`, `guitars.tenancy.W002`/`W003`/`E004`

## Context

Outside a transaction the publisher sets `tenant.*` at session level and caches that it did. A pooler in transaction mode hands the backend to another client between statements, settings intact, so a query can run under another client's tenant or its `tenant.bypass = 'on'`. RLS then matches the wrong rows: it fails **open**. The documented remedy, `server_reset_query = DISCARD ALL`, does not run in transaction mode unless `server_reset_query_always` is on, and managed poolers may not offer that. Alternatives: a system check that refuses the deployment; requiring `atomic()` round every query; publishing and running in one multi-statement string.

## Decision

`GUITARS_TRANSACTION_POOLING`, default `False`. When on, every publish is transaction-local. The execute wrapper runs a statement that has no open transaction as `BEGIN`, publish, statement, `COMMIT`, scoped or not, and caches nothing from it. Every publish also clears each dimension given to any `tenanted_manager()`. Inside a transaction, Django's or a raw `BEGIN`, it opens nothing.

## Why

- **Why unscoped statements too?** They are the ones that inherit a leftover: with no scope there is no value of their own to overwrite it.
- **Why clear every declared dimension?** A new connection cannot remember what another client left. In a rollout the old processes still publish at session level.
- **Why not `atomic()`?** It finds the connection by alias. `_nodb_cursor`, which creates test databases, runs on a connection whose alias is not registered.
- **Why ask the driver for the transaction status?** Django does not see a raw `BEGIN`. Wrapping the statements after one would commit each of them separately, silently.
- **Why re-run on SQLSTATE 25001 rather than list the statements?** PostgreSQL refuses `VACUUM` and its like before doing anything, and knows the list for its own version. None of them is subject to a row policy. Only a lone statement is re-run: `SET TRANSACTION` is refused with the same code, and an `UPDATE` behind it in the same string would run unscoped. A `;` in a comment does not make it several, but after the first quote every `;` counts: a literal can look like a comment and hide a real one. Only the error itself and its cause are read, never `__context__`, or an unrelated failure raised while handling a 25001 would run twice.
- **Why not a multi-statement string?** It needs client-side parameter binding, and changes what the cursor returns.
- **Strongest objection.** Three extra round trips per statement in autocommit. `atomic()` round a group of statements brings that back to one publish per transaction.

## Consequences

**Accepted costs.** The round trips. A procedure that commits cannot be called outside `atomic()` through the wrapper. `copy()`, `stream()` and `callproc()` bypass execute wrappers, as they always have. Server-side cursors must be disabled on the alias (`W003`).

**Reversibility.** Turning the setting off restores the previous behaviour exactly; nothing is stored. The setting name is public API.

## Related

- [Tenancy](../tenancy.md#connection-pooling) · [ADR 0027](0027-guc-cache-is-distrusted-not-keyed.md) (the cache inside a transaction)
