"""Mirror the active tenant frame into PostgreSQL session settings, published lazily
before each statement. **The cache key is deliberately more than the values** -- see
CLAUDE.md's checklist and :func:`_transaction_marker`."""

from __future__ import annotations

import contextlib
import functools
import re
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import connections, transaction
from django.db.backends.signals import connection_created

from guitars.gucs import BYPASS_GUC, VALUE_SEPARATOR, guc_name

from .messages import remediation
from .scope import (
    BYPASS,
    MULTI_VALUE_TYPES,
    TenantScopeViolation,
    get_tenant,
    reject_separator,
)
from .spec import DECLARED_DIMENSIONS


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from django.db.backends.base.base import BaseDatabaseWrapper


__all__ = [
    'desired_state',
    'encode_value',
    'install',
    'install_on',
    'uninstall',
]

_CACHE = '_guitars_tenant_guc'
_SYNCING = '_guitars_tenant_guc_syncing'
_NAMES = '_guitars_tenant_guc_names'
# Each ends the transaction or its savepoint, undoing every ``SET LOCAL``; ``... PREPARED`` is another one's.
_ENDS_ONE = frozenset({'ROLLBACK', 'ABORT', 'COMMIT', 'END'})
_ENDS_ONE_WORD = re.compile(
    r'\b(?:ROLLBACK|ABORT|COMMIT|END)\b', re.I
)  # literals: no backtracking
_ENDS_A_LINE = re.compile(r'[\r\n]')  # as PostgreSQL's scanner ends a ``--`` comment
_COMMENT_SEMICOLON_OR_QUOTE = re.compile(r'--|/\*|[;\'"$]')

# SQLSTATE 42501 insufficient_privilege -- what a WITH CHECK violation raises.
_RLS_SQLSTATE = '42501'
# SQLSTATE 25P02 in_failed_sql_transaction -- every statement is refused until rollback.
_ABORTED_SQLSTATE = '25P02'
# SQLSTATE 25001 active_sql_transaction -- "VACUUM cannot run inside a transaction block".
_REFUSES_A_TRANSACTION_SQLSTATE = '25001'

# libpq's PQTRANS_IDLE, then _INTRANS and _INERROR, which psycopg and psycopg2 both report.
_IDLE = 0
_IN_TRANSACTION = frozenset({2, 3})


def _pooled() -> bool:
    """Whether a transaction-pooling pooler sits in front of PostgreSQL, so that nothing set at
    session level is ours after the statement -- see ``docs/tenancy.md``'s "Connection pooling"."""
    return bool(getattr(settings, 'GUITARS_TRANSACTION_POOLING', False))


def _sqlstate(exc: BaseException) -> str | None:
    """The driver's SQLSTATE for *exc*, whichever driver it came from -- psycopg names it
    ``sqlstate``, psycopg2 ``pgcode``, and guitars pins neither."""
    return getattr(exc, 'sqlstate', None) or getattr(exc, 'pgcode', None)


def _scalar(value: object) -> str:
    """One dimension value as its GUC text, refusing via
    :func:`~guitars.tenancy.scope.reject_separator` -- called here too, not just at scope
    entry, since a pk that was ``None`` at scope open can acquire one before publish."""
    reject_separator(value)
    pk = getattr(value, 'pk', value)
    return '' if pk is None else str(pk)


def encode_value(value: object) -> str:
    """Encode a dimension value as its GUC string (sorted, so it is stable)."""
    if isinstance(value, MULTI_VALUE_TYPES):
        return VALUE_SEPARATOR.join(sorted(_scalar(item) for item in value))
    return _scalar(value)


def desired_state() -> dict[str, str]:
    """The GUC mapping the active frame should produce."""
    active = get_tenant()
    state = {BYPASS_GUC: 'on' if active.get(BYPASS, False) else 'off'}
    for dimension, value in active.items():
        if dimension != BYPASS:
            state[guc_name(dimension)] = encode_value(value)
    return state


def _fingerprint(connection: BaseDatabaseWrapper) -> tuple:
    # Not savepoint_ids: a push or RELEASE reverts no SET LOCAL, yet keyed on them it cost a
    # republish at both ends of every nested atomic(). A rollback is _distrust()'s; a commit,
    # which reverts them all, is _marker_live's.
    return (connection.in_atomic_block,)


def _transaction_marker(
    connection: BaseDatabaseWrapper, superseded: Callable[[], None] | None = None
) -> Callable[[], None]:
    """Register a no-op commit hook whose *presence* identifies this transaction --
    :func:`_fingerprint` alone can't distinguish two sibling ``atomic()`` blocks. A
    ``superseded`` marker is replaced *in place*, never filtered out."""

    def marker() -> None:
        """Never does anything -- only its presence carries information."""

    if superseded is not None:
        # Fresh savepoint ids: this marker vouches for the SET LOCAL just issued. A dead
        # superseded isn't found, and we fall through to a plain registration below.
        entry = (set(connection.savepoint_ids), marker, False)
        for index, existing in enumerate(connection.run_on_commit):
            if existing[1] is superseded:
                connection.run_on_commit[index] = entry  # ty: ignore[invalid-assignment]
                return marker
    transaction.on_commit(marker, using=connection.alias)
    return marker


def _marker_live(connection: BaseDatabaseWrapper, marker: Callable[[], None] | None) -> bool:
    if marker is None:  # published at session level; no transaction to outlive
        return True
    return any(hook is marker for _, hook, *_ in connection.run_on_commit)


def _issue(connection: BaseDatabaseWrapper, sql: str, params: list | None = None) -> None:
    """Run a statement of the publisher's own, which :func:`_wrapper` must not publish for."""
    setattr(connection, _SYNCING, True)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
    finally:
        setattr(connection, _SYNCING, False)


def _publish(connection: BaseDatabaseWrapper, state: dict[str, str]) -> None:
    pooled = _pooled()
    cached = getattr(connection, _CACHE, None)
    previous = cached[0] if cached else {}
    updates = dict(state)
    # Every dimension ever published here, absent now, must be cleared, or a policy would keep
    # matching a tenant nobody is scoped to. Not just the last frame's: a clear made inside a
    # transaction is undone when it ends, and the cache holds only the desired state.
    for stale in (*previous, *getattr(connection, _NAMES, ())):
        updates.setdefault(stale, '')
    if pooled:
        # The backend may carry a leftover some *other* client set at session level, which this
        # connection never published and so cannot remember: clear all that a policy may read.
        for dimension in DECLARED_DIMENSIONS:
            updates.setdefault(guc_name(dimension), '')

    # Transaction-local inside a block: it then cannot outlive the block, so a commit or
    # rollback can't leave a value we'd wrongly believe is still set.
    is_local = pooled or connection.in_atomic_block
    fragments = ', '.join(['set_config(%s, %s, %s)'] * len(updates))
    params: list[str | bool] = []
    for name, value in updates.items():
        params += [name, value, is_local]

    with _unprepared_in_a_pipeline(connection):
        _issue(connection, f'SELECT {fragments}', params)  # noqa: S608 - fixed fragments, bound params
    # Never forgotten: a clear is undone by a rollback of a transaction Django cannot see (a raw
    # BEGIN), and only the name says what to clear then. Dimension names are model field names.
    setattr(connection, _NAMES, getattr(connection, _NAMES, frozenset()) | updates.keys())
    if not _ends_in_sight(connection):
        # Nothing would say when it is reverted, not even once autocommit is back on.
        setattr(connection, _CACHE, None)
        return
    # Registered only after the write landed, so a failed publish leaves no marker
    # claiming this transaction is already up to date -- and the one it replaces is
    # swapped out in place, only once there is a successor.
    marker = (
        _transaction_marker(connection, superseded=cached[2] if cached else None)
        if is_local
        else None
    )
    setattr(connection, _CACHE, (state, _fingerprint(connection), marker))


def _walk_chain(exc: BaseException) -> Iterator[BaseException]:
    """Walk *exc*'s cause/context chain, cycle-safe. Both links: ``__cause__`` (Django's
    ``raise ... from``) and ``__context__`` (a bare re-raise). Tracked by identity, since
    an exception free to define ``__eq__`` could make two distinct links look the same."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _aborted_transaction(exc: BaseException) -> bool:
    """Whether *exc* is "the transaction is already aborted", anywhere in its chain."""
    return any(_sqlstate(link) == _ABORTED_SQLSTATE for link in _walk_chain(exc))


def _in_pipeline(connection: BaseDatabaseWrapper) -> bool:
    """Whether psycopg 3's pipeline mode is on: results come later, all since the last sync is one
    implicit transaction, and a failure in it undoes what was sent before."""
    if connection.vendor != 'postgresql':
        return False
    driver = connection.connection  # None for a cursor that outlived a close()
    return driver is not None and bool(getattr(driver.info, 'pipeline_status', 0))  # not psycopg2


@contextlib.contextmanager
def _unprepared_in_a_pipeline(connection: BaseDatabaseWrapper) -> Iterator[None]:
    """psycopg records a prepared name when it sends it, though after an earlier failure the server
    skips it: a publish repeated enough to be prepared would then fail for good."""
    if not _in_pipeline(connection):
        yield
        return
    driver = connection.connection
    threshold, driver.prepare_threshold = driver.prepare_threshold, None
    try:
        yield
    finally:
        driver.prepare_threshold = threshold


def _ends_in_sight(connection: BaseDatabaseWrapper) -> bool:
    """Whether what reverts a publish made now is something we see. Under ``set_autocommit(False)``
    or a raw ``BEGIN`` it is not: a ``rollback()`` by hand sends no statement through a wrapper."""
    if _in_pipeline(connection):
        return False
    if connection.in_atomic_block:
        return connection.commit_on_exit  # False for an atomic() inside a manual transaction
    return connection.autocommit and not _pooled() and not _in_transaction(connection)


def _ensure(connection: BaseDatabaseWrapper) -> None:
    if connection.vendor != 'postgresql':
        return
    state = desired_state()
    cached = getattr(connection, _CACHE, None)
    if cached is not None and _ends_in_sight(connection):
        cached_state, cached_fingerprint, marker = cached
        if (
            cached_state == state
            and cached_fingerprint == _fingerprint(connection)
            and _marker_live(connection, marker)
        ):
            return
    try:
        _publish(connection, state)
    except Exception as exc:  # noqa: BLE001 - narrowed immediately below
        if not _aborted_transaction(exc):
            raise
        # Postgres refuses every statement until rollback, including the recovery ROLLBACK
        # TO SAVEPOINT itself; raising here would wedge the connection permanently. Cannot
        # fail open: the cache is untouched and no statement can run while aborted.
        return


def _rls_violation(exc: BaseException) -> BaseException | None:
    """The RLS-violating error in ``exc``'s chain, if any -- the SQLSTATE-carrying error is
    usually a link down, not what we're handed. English-only message test separates it
    from an ordinary ``permission denied`` sharing the same SQLSTATE 42501."""
    for link in _walk_chain(exc):
        if _sqlstate(link) == _RLS_SQLSTATE and 'row-level security' in str(link).lower():
            return link
    return None


def _distrust(connection: BaseDatabaseWrapper) -> None:
    """Force the next statement to republish. For a statement that ends a transaction or its
    savepoint, which reverts a ``SET LOCAL`` the cache has already recorded -- including the
    one just made on that very statement."""
    cached = getattr(connection, _CACHE, None)
    if cached is not None:
        setattr(connection, _CACHE, (cached[0], None, cached[2]))


def _resync_driver(connection: BaseDatabaseWrapper) -> None:
    """After a raw ``COMMIT`` psycopg2 believes its transaction still open and starts none, so the
    next ``SET LOCAL`` would be lost at once. Its own ``rollback()``, of nothing, corrects that."""
    if connection.vendor != 'postgresql' or connection.autocommit:
        return
    from django.db.backends.postgresql import psycopg_any  # noqa: PLC0415 - needs a driver

    if (
        psycopg_any.is_psycopg3
    ):  # needs none, and refuses a rollback() inside its own transaction()
        return
    driver = connection.connection  # pragma: no cover - by tests/test_psycopg2.py, in a subprocess
    if driver is not None and driver.info.transaction_status == _IDLE:  # pragma: no cover
        driver.rollback()


def _skip_noise(sql: str, at: int) -> int:
    """Index of the first character at or after *at* that is not whitespace or a comment. A scan,
    not a pattern: this runs on every statement, and a backtracking one hangs the connection."""
    size = len(sql)
    while at < size:
        if sql[at].isspace():
            at += 1
        elif sql.startswith('--', at):
            end = _ENDS_A_LINE.search(sql, at)
            at = end.end() if end else size
        elif sql.startswith('/*', at):
            depth, at = 1, at + 2  # PostgreSQL nests them
            while at < size and depth:
                if sql.startswith('/*', at):
                    depth, at = depth + 1, at + 2
                elif sql.startswith('*/', at):
                    depth, at = depth - 1, at + 2
                else:
                    at += 1
            if depth:
                return size
        else:
            break
    return at


def _word(sql: str, at: int) -> tuple[str, int]:
    """The next keyword, upper-cased, and the index after it."""
    at = _skip_noise(sql, at)
    end = at
    while end < len(sql) and (sql[end].isalnum() or sql[end] == '_'):
        end += 1
    return sql[at:end].upper(), end


def _text(sql: object) -> str | None:
    """*sql* as text, or ``None`` for a driver object, unreadable without a connection."""
    if isinstance(sql, bytes):
        return sql.decode('utf-8', 'replace')
    return sql if isinstance(sql, str) else None


def _readable(connection: BaseDatabaseWrapper, sql: object) -> object:
    """*sql* with a driver object (``psycopg.sql``, ``t'...'``) rendered, so that a ``BEGIN`` or
    ``COMMIT`` in one is recognised."""
    as_string = getattr(sql, 'as_string', None)
    if type(sql).__module__ == 'string.templatelib':  # pragma: no cover - needs Python 3.14
        from psycopg import sql as driver_sql  # noqa: PLC0415 - optional: psycopg2 has none

        as_string = functools.partial(driver_sql.as_string, sql)
    if as_string is None:
        return sql
    with connection.wrap_database_errors:
        return as_string(connection.connection)


def _reverts_a_set(sql: object) -> bool:
    """Whether *sql* undoes every ``SET LOCAL``: a statement that begins ``ROLLBACK``, ``ABORT``,
    ``COMMIT`` or ``END`` (``AND CHAIN`` included), or a multi-statement string containing one.
    Text and bytes only; see :func:`_readable` for a driver object."""
    sql = _text(sql)
    if sql is None:
        return False
    word, at = _word(sql, 0)
    if word in _ENDS_ONE:
        return _word(sql, at)[0] != 'PREPARED'
    body = sql.rstrip().rstrip(';')
    return ';' in body and _ENDS_ONE_WORD.search(body) is not None


def _lone_statement(sql: object) -> str | None:
    """*sql* as text if it is one statement, else ``None``: with more behind it, or unreadable, it
    may read or write rows whatever its first word says. A ``;`` in a comment does not count, but
    past a quote every ``;`` does, the safe way: a literal like ``'--'`` may hide a real one."""
    sql = _text(sql)
    if sql is None:
        return None
    at = 0
    while found := _COMMENT_SEMICOLON_OR_QUOTE.search(sql, at):
        at = found.start()
        if found[0] == ';':
            while sql.startswith(';', at):
                at = _skip_noise(sql, at + 1)
            return sql if at == len(sql) else None
        if found[0] in {"'", '"', '$'}:
            return None if ';' in sql[at:].rstrip().rstrip(';') else sql
        at = _skip_noise(sql, at)
    return sql


def _opens_a_transaction(sql: object) -> bool:
    """Whether *sql* starts with ``BEGIN``/``START TRANSACTION``, whatever follows it."""
    return _word(_text(sql) or '', 0)[0] in {'BEGIN', 'START'}


def _sets_the_transaction(sql: object) -> bool:
    """Whether *sql* is a lone ``SET TRANSACTION``: PostgreSQL refuses it after any query, a publish
    included, and it reads no row. The statement after it publishes."""
    text = _text(sql) or ''
    word, at = _word(text, 0)
    if word != 'SET' or _word(text, at)[0] != 'TRANSACTION':
        return False
    return _lone_statement(text) is not None


def _controls_a_pipeline(connection: BaseDatabaseWrapper, sql: object) -> bool:
    """Whether *sql* is a lone ``BEGIN`` or ``ROLLBACK`` in a pipeline, which a publish before it
    would break: refused in an aborted transaction, it takes the ``ROLLBACK`` along. Neither reads
    a row, as a ``COMMIT`` may through a deferred trigger."""
    if not _in_pipeline(connection):
        return False
    word = _word(_text(sql) or '', 0)[0]
    return word in {'BEGIN', 'START', 'ROLLBACK', 'ABORT'} and _lone_statement(sql) is not None


def _in_transaction(connection: BaseDatabaseWrapper) -> bool:
    """Whether the driver has a transaction open, Django's or not."""
    driver = connection.connection  # None for a cursor that outlived a close()
    return driver is not None and driver.info.transaction_status in _IN_TRANSACTION


def _needs_own_transaction(connection: BaseDatabaseWrapper, sql: object) -> bool:
    """Whether no transaction is open for a ``SET LOCAL`` to live in. The driver is asked, not only
    Django, which cannot see a raw ``BEGIN``: wrapping what follows one would commit it piecemeal."""
    if connection.vendor != 'postgresql' or not _pooled():
        return False
    if connection.in_atomic_block or not connection.get_autocommit():
        return False
    # A pipeline is a transaction already, and one of ours that failed in it would stay open.
    if _in_transaction(connection) or _in_pipeline(connection):
        return False
    # With more behind the BEGIN, that needs the scope published before it.
    return not _opens_a_transaction(sql) or _lone_statement(sql) is None


def _refuses_a_transaction(exc: BaseException) -> bool:
    """Whether PostgreSQL refused the statement *exc* came from for being in a transaction. Never
    ``__context__``: an older 25001 being handled would send an unrelated failure round again."""
    return _REFUSES_A_TRANSACTION_SQLSTATE in (
        _sqlstate(exc),
        exc.__cause__ and _sqlstate(exc.__cause__),
    )


def _in_own_transaction(
    connection: BaseDatabaseWrapper, sql: object, statement: Callable[[], object]
) -> object:
    """Run *statement*, which sends *sql*, in a short transaction carrying the frame. Not
    ``atomic()``: it finds the connection by alias, and ``_nodb_cursor``'s is not registered."""
    state = desired_state()  # first: a refused value must not leave a transaction open
    try:
        _issue(connection, 'BEGIN')
        _publish(connection, state)
        result = statement()
        # Still open after a BEGIN of the caller's, it is theirs to end: ``BEGIN; LOCK TABLE ...``.
        if not (_opens_a_transaction(sql) and _in_transaction(connection)):
            _issue(connection, 'COMMIT')
    except BaseException as exc:
        try:
            _issue(connection, 'ROLLBACK')
        except Exception:  # noqa: BLE001 - as atomic() does: drop it, and raise the first error
            connection.close()
        if not _refuses_a_transaction(exc) or _lone_statement(sql) is None:
            raise
    else:
        return result
    # VACUUM, CREATE DATABASE, CREATE INDEX CONCURRENTLY: refused before doing anything, and none
    # is subject to a row policy. PostgreSQL says which they are, so no list here can go stale. Not
    # a string of several: SET TRANSACTION is refused alike, and what follows it would run unscoped.
    return statement()


def _wrapper(
    execute: Callable, sql: str, params: object, many: bool, context: dict[str, object]
) -> object:
    connection: BaseDatabaseWrapper = context['connection']  # ty: ignore[invalid-assignment]
    # Re-entrancy guard: _publish issues SQL of its own through this same path.
    syncing = getattr(connection, _SYNCING, False)
    statement = functools.partial(execute, sql, params, many, context)
    text = _readable(connection, sql)
    own_transaction = not syncing and _needs_own_transaction(connection, text)
    unscoped = _sets_the_transaction(text) or _controls_a_pipeline(connection, text)
    if not (syncing or own_transaction or unscoped):
        _ensure(connection)
    try:
        return _in_own_transaction(connection, text, statement) if own_transaction else statement()
    except Exception as exc:
        violation = _rls_violation(exc)
        if violation is None:
            raise
        # TenantScopeViolation, not Missing: last-resort layer (joins, cascades, raw SQL),
        # so a rejection may mean no scope was ever opened -- filed as a violation anyway
        # since both share the TenantScopeError base a caller can catch either way.
        raise TenantScopeViolation(
            f'write rejected by a tenant policy -- the row does not belong to the '
            f'active tenant, or no tenant scope is active -- {remediation("write")} '
            f'Database said: {violation}'
        ) from exc
    finally:
        # In ``finally``: a stale cache fails open, one extra republish does not.
        # One that still cannot be read may have ended the transaction.
        if not syncing and (_reverts_a_set(text) or _text(text) is None):
            _distrust(connection)
            _resync_driver(connection)


def install_on(connection: BaseDatabaseWrapper) -> None:
    """Attach the wrapper to one connection and forget its cached GUC state."""
    if hasattr(connection, _CACHE):
        delattr(connection, _CACHE)
    if _wrapper not in connection.execute_wrappers:
        connection.execute_wrappers.append(_wrapper)


def _on_connection_created(
    sender: object, connection: BaseDatabaseWrapper, **kwargs: object
) -> None:
    # A brand-new session has no GUCs set, so the cache must start empty -- install_on()
    # clears it. This is also what makes a reconnect safe.
    install_on(connection)


def install() -> None:
    """Publish the tenant frame on every connection, now and in future. Idempotent."""
    connection_created.connect(_on_connection_created, dispatch_uid=_CACHE)
    for alias in connections:
        install_on(connections[alias])


def uninstall() -> None:
    """Detach the wrapper everywhere. For tests."""
    connection_created.disconnect(dispatch_uid=_CACHE)
    for alias in connections:
        connection = connections[alias]
        if _wrapper in connection.execute_wrappers:
            connection.execute_wrappers.remove(_wrapper)
        if hasattr(connection, _CACHE):
            delattr(connection, _CACHE)
