# Behind a transaction pooler

With `GUITARS_TRANSACTION_POOLING = True` the tenant scope never outlives the transaction it was published in. [Tenancy](tenancy.md#connection-pooling) says when to set it, and [ADR 0045](adr/0045-a-statement-outside-a-transaction-brings-its-own.md) why it works this way.

- **It costs three extra round trips per statement outside `atomic()`.** Group statements in `atomic()`, or set `ATOMIC_REQUESTS`.
- **Set `DISABLE_SERVER_SIDE_CURSORS = True` on the alias too**, as Django asks for this mode; `guitars.tenancy.W003` warns when it is missing. An `iterator()` outside a transaction otherwise fetches from a backend that does not hold its cursor. On an alias that connects **directly**, set it to `False` explicitly: server-side cursors stay on and `W003` skips that alias. Never do that on a pooled one.
- **A statement that refuses a transaction block** (`VACUUM`, `CREATE DATABASE`, `CREATE INDEX CONCURRENTLY`) is refused by PostgreSQL before it does anything and is then sent bare, unscoped, if it is a single statement. A `;` in a comment does not make it two, unless a quote (`'`, `"` or `$`) comes before the comment. A procedure that commits (`CALL`) fails instead: run it on a direct connection.
- **Your own raw `BEGIN` stays yours**, alone or first in a string (`BEGIN; LOCK TABLE ...`): nothing is committed until you end it. One further along (`SELECT 1; BEGIN`) is not seen, and is committed with its string. Give an isolation level on a lone `BEGIN ISOLATION LEVEL ...`, or in a `SET TRANSACTION` of its own right after it (not `SET transaction_isolation TO ...`): with more behind it in the same string, PostgreSQL refuses it, because the scope is published first.
- **In psycopg 3's pipeline mode** a statement outside `atomic()` gets no `BEGIN` and `COMMIT`: what the pipeline sends between two syncs is one transaction already, and each statement carries its scope into it. So run `VACUUM` and its like outside the pipeline.
- **What never reaches an execute wrapper is not published for**, in either mode: `cursor.copy()`, `cursor.stream()`, `cursor.callproc()`, and whatever follows a `COMMIT` in one multi-statement string. Run a statement in the same `atomic()` first.
- **Only the tenant settings are covered.** Your own session state (`SET`, `pg_advisory_lock`, `LISTEN`) is as unsafe behind such a pooler as without guitars.

## Resetting the backend instead

The alternative is a reset between transactions: pgbouncer's `server_reset_query = DISCARD ALL` **does not run in transaction mode** unless `server_reset_query_always = 1`. `guitars.tenancy.W002` warns when `DISABLE_SERVER_SIDE_CURSORS`, Django's own signal for this mode, is on without the setting. `tests/test_transaction_pooling.py` shows the leak and the fix against a real pgbouncer (`docker compose --profile pooling up -d --wait`).
