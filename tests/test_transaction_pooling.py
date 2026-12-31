"""``GUITARS_TRANSACTION_POOLING``: nothing is published at session level, and a statement outside
``atomic()`` carries its scope in a transaction of its own. The leftover another client would leave
on a pooled backend is planted with the bare driver, which the publisher never sees."""

from __future__ import annotations

import socket
from contextlib import contextmanager

import pytest
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test.utils import override_settings
from psycopg import sql as driver_sql

from guitars.gucs import guc_name
from guitars.tenancy import TenantScopeViolation, TenantValueError, guc, tenancy_bypassed, tenant
from tests.conftest import execute, rows, scalar
from tests.testapp.models import Band, Label, Release


_LABEL_GUC = guc_name('label')
_COUNT = f'SELECT count(*) FROM {Release._meta.db_table}'
_IDLE, _INTRANS = 0, 2


def _status() -> int:
    return int(connection.connection.info.transaction_status)


def _leave_behind(**settings: object) -> None:
    """What another client of the pooler left on this backend, unseen by the publisher."""
    for name, value in settings.items():
        connection.connection.execute(
            'SELECT set_config(%s, %s, false)', [guc_name(name), str(value)]
        )


def _session_value(name: str) -> str | None:
    """The setting as the next client would find it: read by the driver, so not published for."""
    query = 'SELECT current_setting(%s, true)'
    return connection.connection.execute(query, [guc_name(name)]).fetchone()[0]


@contextmanager
def _issued():
    """Every statement in the order it is sent. ``connection.queries`` logs one as it finishes."""
    sent: list[str] = []

    def record(execute, sql, params, many, context):
        sent.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield sent


@pytest.fixture
def pooled(transactional_db, tenants, settings):
    """Two tenants' rows, seeded before the mode goes on, and a connection as a new process has it:
    the names it has published outlive ``close()``, and would clear a leftover from memory."""
    connection.close()
    vars(connections['default']).pop(guc._NAMES, None)  # not `connection`, which is a proxy
    settings.GUITARS_TRANSACTION_POOLING = True
    connection.ensure_connection()
    yield tenants
    connection.close()


class TestAStatementOutsideATransaction:
    def test_it_runs_in_a_transaction_of_its_own(self, pooled):
        with tenant(label=pooled.a), _issued() as issued:
            assert scalar(_COUNT) == 1

        begin, publish, *rest = issued
        assert (begin, rest) == ('BEGIN', [_COUNT, 'COMMIT'])
        assert 'set_config' in publish
        assert _status() == _IDLE

    @pytest.mark.parametrize('scope', ['tenant', 'bypass', 'none'])
    def test_nothing_is_left_on_the_session(self, pooled, scope):
        if scope == 'tenant':
            with tenant(label=pooled.a):
                assert scalar(_COUNT) == 1
        elif scope == 'bypass':
            with tenancy_bypassed():
                assert scalar(_COUNT) == 2
        else:
            assert scalar(_COUNT) == 0

        assert _session_value('label') in (None, '')
        assert _session_value('bypass') in (None, '')

    def test_every_statement_publishes_again(self, pooled):
        """No cache across transactions: the next one may be on another backend."""
        with tenant(label=pooled.a):
            for _ in range(2):
                assert scalar(_COUNT) == 1
                _leave_behind(label=pooled.b.pk)

    def test_the_orm_reads_and_writes_in_scope(self, pooled):
        with tenant(label=pooled.a):
            Release.objects.create(title='another')
            assert Release.objects.filter(title='another').update(title='renamed') == 1
            assert {r.title for r in Release.objects.all()} == {'release-a', 'renamed'}

    def test_executemany_is_one_transaction(self, pooled):
        insert = f'INSERT INTO {Band._meta.db_table} (id, name, nickname) VALUES (%s, %s, %s)'
        with pytest.raises(IntegrityError), connection.cursor() as cursor:
            cursor.executemany(insert, [(9001, 'a', 'a'), (9001, 'b', 'b')])

        assert not Band.objects.filter(pk=9001).exists()

    def test_a_server_side_cursor_is_filled_before_its_scope_ends(self, pooled):
        """``WITH HOLD`` is materialised at commit, where the ``SET LOCAL`` still stands."""
        with tenant(label=pooled.a):
            titles = [release.title for release in Release.objects.iterator(chunk_size=1)]

        assert titles == ['release-a']


class TestALeftoverIsNeverRead:
    """The connection has published nothing, so it cannot remember what there is to clear."""

    @pytest.mark.parametrize('in_atomic', [False, True])
    @pytest.mark.parametrize('leftover', ['label', 'bypass'])
    def test_with_no_scope(self, pooled, leftover, in_atomic):
        _leave_behind(**{leftover: 'on' if leftover == 'bypass' else pooled.b.pk})

        if in_atomic:
            with transaction.atomic():
                assert scalar(_COUNT) == 0
        else:
            assert scalar(_COUNT) == 0

    def test_with_another_tenants_scope(self, pooled):
        _leave_behind(label=pooled.b.pk, bypass='on')

        with tenant(label=pooled.a):
            assert rows(f'SELECT title FROM {Release._meta.db_table}') == [('release-a',)]

    def test_the_default_mode_does_read_it(self, pooled, settings):
        """The control: without the setting, this very leftover is another tenant's row."""
        settings.GUITARS_TRANSACTION_POOLING = False
        _leave_behind(label=pooled.b.pk)

        assert scalar(_COUNT) == 1


class TestInsideATransaction:
    def test_atomic_publishes_once_and_opens_nothing(self, pooled):
        with tenant(label=pooled.a), transaction.atomic():
            with _issued() as issued:
                assert scalar(_COUNT) == scalar(_COUNT) == 1

        assert ['set_config' in sql for sql in issued] == [True, False, False]

    def test_sibling_blocks_each_publish(self, pooled):
        with tenant(label=pooled.a):
            for _ in range(2):
                with transaction.atomic():
                    assert scalar(_COUNT) == 1
                _leave_behind(label=pooled.b.pk)

    def test_a_raw_begin_is_the_callers_transaction(self, pooled):
        """Django cannot see it, and committing each statement would undo its atomicity."""
        with tenant(label=pooled.a):
            execute('/* mine */ BEGIN;')
            assert _status() == _INTRANS
            Release.objects.create(title='discarded')
            assert scalar(_COUNT) == 2
            execute('ROLLBACK')
            assert _status() == _IDLE
            assert scalar(_COUNT) == 1

    @pytest.mark.parametrize(
        'opener',
        [
            'BEGIN; -- start',
            "START TRANSACTION; SET LOCAL lock_timeout = '5s'",
            driver_sql.SQL('BEGIN'),
            driver_sql.SQL('BEGIN; SELECT 1'),
        ],
    )
    def test_a_transaction_the_caller_leaves_open_stays_theirs(self, pooled, opener):
        with tenant(label=pooled.a):
            before = scalar(f'SELECT title FROM {Release._meta.db_table}')
            execute(opener)
            assert _status() == _INTRANS
            execute(f"UPDATE {Release._meta.db_table} SET title = 'changed'")
            execute('ROLLBACK')

            assert scalar(f'SELECT title FROM {Release._meta.db_table}') == before

    @pytest.mark.parametrize('opener', ['BEGIN', 'BEGIN; SELECT 1'])
    def test_a_template_string_opens_one_too(self, pooled, opener):
        """``t'BEGIN'``: psycopg runs a template string, which has no ``as_string()``."""
        template = pytest.importorskip('string.templatelib').Template
        with tenant(label=pooled.a):
            execute(template(opener))
            assert _status() == _INTRANS
            Release.objects.create(title='discarded')
            execute('ROLLBACK')

            assert scalar(_COUNT) == 1

    def test_a_commit_as_a_driver_object_ends_the_published_scope(self, pooled):
        _leave_behind(bypass='on')
        with transaction.atomic():
            assert scalar(_COUNT) == 0
            execute(driver_sql.SQL('COMMIT'))
            assert scalar(_COUNT) == 0

    def test_a_commit_as_a_template_string_ends_it_too(self, pooled):
        template = pytest.importorskip('string.templatelib').Template
        _leave_behind(bypass='on')
        with transaction.atomic():
            assert scalar(_COUNT) == 0
            execute(template('COMMIT'))
            assert scalar(_COUNT) == 0

    def test_an_aborted_raw_transaction_can_be_rolled_back(self, pooled):
        with tenant(label=pooled.a):
            execute('START TRANSACTION')
            with pytest.raises(DatabaseError):
                execute('SELECT 1 / 0')
            execute('ROLLBACK')

            assert scalar(_COUNT) == 1

    def test_a_begin_with_statements_behind_it_is_published_for(self, pooled):
        _leave_behind(label=pooled.b.pk)

        with tenant(label=pooled.a):
            execute(f"BEGIN; UPDATE {Release._meta.db_table} SET title = 'seen'; COMMIT")

        with tenancy_bypassed():
            titles = set(Release.objects.values_list('title', flat=True))
        assert titles == {'seen', 'release-b'}

    @pytest.mark.parametrize('outside', [False, True])
    def test_a_manual_commit_with_autocommit_off(self, pooled, outside):
        """``commit()`` sends no statement the publisher sees, and would keep the marker's hook of a
        cached publish live. A read between the two blocks would hide that, so go without too."""
        connection.set_autocommit(False)
        try:
            with tenant(label=pooled.a):
                for _ in range(2):
                    with transaction.atomic():
                        assert scalar(_COUNT) == 1
                    if outside:
                        assert scalar(_COUNT) == 1
                    connection.commit()
        finally:
            connection.rollback()
            connection.set_autocommit(True)


class TestAFailedStatement:
    def test_it_is_rolled_back_and_the_connection_is_usable(self, pooled):
        with tenant(label=pooled.a):
            with pytest.raises(DatabaseError, match='division by zero'):
                execute('SELECT 1 / 0')
            assert _status() == _IDLE
            assert scalar(_COUNT) == 1

    def test_a_rejected_write_still_names_the_scope(self, pooled):
        insert = f"INSERT INTO {Release._meta.db_table} (title, label_id) VALUES ('x', %s)"
        with tenant(label=pooled.a), pytest.raises(TenantScopeViolation):
            execute(insert, params=[pooled.b.pk])

        assert _status() == _IDLE

    def test_a_constraint_deferred_to_the_commit_is_raised(self, pooled):
        """The foreign key is ``DEFERRABLE INITIALLY DEFERRED``: only the COMMIT can fail."""
        insert = f"INSERT INTO {Release._meta.db_table} (title, label_id) VALUES ('x', 987654)"
        with tenancy_bypassed(), pytest.raises(IntegrityError):
            execute(insert)

        assert _status() == _IDLE

    def test_a_value_refused_at_publish_opens_nothing(self, pooled):
        unsaved = Label(name='late')
        with tenant(label=unsaved):
            unsaved.pk = 'a,b'
            with pytest.raises(TenantValueError):
                scalar('SELECT 1')

        assert _status() == _IDLE

    def test_an_interrupt_after_the_begin_leaves_nothing_open(self, pooled):
        def interrupt(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql == 'BEGIN':
                raise KeyboardInterrupt
            return result

        with connection.execute_wrapper(interrupt), pytest.raises(KeyboardInterrupt):
            execute('SELECT 1')

        assert _status() == _IDLE

    def test_a_connection_that_cannot_roll_back_is_dropped(self, pooled):
        with pytest.raises(DatabaseError):
            execute('SELECT pg_terminate_backend(pg_backend_pid())')

        assert connection.connection is None
        assert scalar('SELECT 1') == 1


class TestAStatementThatRefusesATransaction:
    def test_the_isolation_level_after_a_raw_begin(self, pooled):
        with tenant(label=pooled.a):
            execute('BEGIN')
            execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')

            assert scalar('SHOW transaction_isolation') == 'repeatable read'
            assert scalar(_COUNT) == 1
            execute('ROLLBACK')

    def test_vacuum_runs_bare(self, pooled):
        execute(f'VACUUM {Band._meta.db_table}')

        assert _status() == _IDLE

    @pytest.mark.parametrize(
        'form',
        [
            '-- note; with a semicolon\n{};',
            "-- don't; stop at a quote\n{};",
            '/* a; /* nested; */ b; */ {}',
            '{}; -- done; at last',
        ],
    )
    def test_a_semicolon_in_a_comment_is_not_a_second_statement(self, pooled, form):
        table = Band._meta.db_table
        try:
            execute(form.format(f'CREATE INDEX CONCURRENTLY guitars_probe ON {table} (name)'))

            assert scalar("SELECT to_regclass('guitars_probe') IS NOT NULL")
        finally:
            execute('DROP INDEX IF EXISTS guitars_probe')

    def test_djangos_unregistered_connection(self, pooled):
        """``CREATE DATABASE`` for a test run goes through one, whose alias resolves to nothing."""
        with connection._nodb_cursor() as cursor:
            assert guc._wrapper in cursor.db.execute_wrappers
            cursor.execute('SELECT 1')
            assert cursor.fetchone() == (1,)
            with pytest.raises(DatabaseError, match='does not exist'):
                cursor.execute('DROP DATABASE guitars_no_such_database')

    @pytest.mark.parametrize('form', ['string', 'after a carriage return', 'procedure'])
    def test_a_refusal_that_carries_data_statements_is_raised(self, pooled, form):
        """``SET TRANSACTION`` is refused with the same SQLSTATE, after the publish. Sent again
        bare, what follows it would run under whatever the last client left."""
        body = (
            'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; '
            f"UPDATE {Release._meta.db_table} SET title = 'leaked'"
        )
        if form == 'procedure':
            execute(
                'CREATE OR REPLACE PROCEDURE guitars_probe() LANGUAGE plpgsql '
                f'AS $$ BEGIN {body}; END $$'
            )
            body = 'CALL guitars_probe()'
        elif form == 'after a carriage return':  # which ends a comment, as a newline does
            body = f'-- x\r{body}'
        _leave_behind(label=pooled.b.pk)

        try:
            with pytest.raises(DatabaseError, match='must be called before any query'):
                execute(body)
            with tenancy_bypassed():
                assert not Release.objects.filter(title='leaked').exists()
        finally:
            execute('DROP PROCEDURE IF EXISTS guitars_probe()')

    def test_an_older_refusal_does_not_rerun_an_unrelated_failure(self, pooled):
        """Handling a 25001 puts it in the next error's ``__context__``."""
        with _issued() as attempts:
            try:
                with transaction.atomic():
                    execute('VACUUM')
            except DatabaseError:
                with pytest.raises(DatabaseError, match='division by zero'):
                    execute('SELECT 1 / 0')

        assert attempts.count('SELECT 1 / 0') == 1


@pytest.mark.parametrize(
    ('sql', 'opens'),
    [
        ('BEGIN', True),
        (b'begin;', True),
        ('-- x\nSTART TRANSACTION READ ONLY', True),
        ('-- x\rBEGIN', True),
        ('BEGIN; SELECT 1', True),
        ('SELECT 1; BEGIN', False),
        ('SELECT 1', False),
        (object(), False),
    ],
)
def test_what_opens_a_transaction(sql, opens):
    assert guc._opens_a_transaction(sql) is opens


@pytest.mark.parametrize(
    ('sql', 'lone'),
    [
        ('SELECT 1', True),
        (b'SELECT 1 ; ;\n', True),
        ('-- a; b\nSELECT 1; /* c; */ ; -- d;', True),
        ("SELECT ';'", False),  # the safe way
        ("SELECT '--;'; -- after a quote", False),
        ('SELECT 1; SELECT 2', False),
        ('SELECT 1; -- c\nSELECT 2', False),
        ('SELECT 1; -- c\rSELECT 2', False),
        ('SELECT 1 /* c */; SELECT 2', False),
        # What only looks like a comment, inside a quote, must not hide the second statement.
        ("SELECT '--'; SELECT 2", False),
        ("SELECT ';--'; SELECT 2", False),
        ("SELECT '/*'; SELECT 2", False),
        ('SELECT 1 AS ";/*"; SELECT 2', False),
        ('SELECT $$;--$$; SELECT 2', False),
        ('SELECT $a$--$a$; SELECT 2', False),
        (object(), False),
    ],
)
def test_what_is_a_lone_statement(sql, lone):
    assert (guc._lone_statement(sql) is not None) is lone


def test_another_vendor_is_left_alone(settings):
    settings.GUITARS_TRANSACTION_POOLING = True

    assert guc._needs_own_transaction(connections['nonpg'], 'SELECT 1') is False


# ──────────────────────────────── a real transaction pooler ──────────────────────────────── #


def _pgbouncer_is_up() -> bool:
    try:
        with socket.create_connection(('localhost', 6432), timeout=0.5):
            return True
    except OSError:
        return False


@pytest.fixture
def clients(transactional_db, tenants):
    """Two Django connections through PgBouncer, whose pool is one backend per database. Reaped
    at the end: a server connection the pooler keeps would block dropping the test database."""
    made = []
    for alias in ('pooler_a', 'pooler_b'):
        client = connections['default'].copy(alias)
        client.settings_dict.update(HOST='localhost', PORT=6432, DISABLE_SERVER_SIDE_CURSORS=True)
        connections[alias] = client
        made.append(client)
    pids = {_ask(client, 'SELECT pg_backend_pid()') for client in made}
    assert len(pids) == 1, 'the clients must share a backend for a leak to be possible'
    yield made
    for client in made:
        client.close()
        del connections[client.alias]
    execute('SELECT pg_terminate_backend(%s)', params=[pids.pop()])


def _ask(client, query: str):
    with client.cursor() as cursor:
        cursor.execute(query)
        return cursor.fetchone()[0]


@pytest.mark.skipif(
    not _pgbouncer_is_up(),
    reason='pgbouncer is not listening on :6432 -- run `docker compose --profile pooling up -d --wait`',
)
class TestBehindPgbouncer:
    _TITLES = f"SELECT string_agg(title, ',') FROM {Release._meta.db_table}"

    def _interleave(self, clients, tenants) -> list:
        a, b = clients
        seen = []
        for _ in range(2):
            with tenant(label=tenants.a):
                seen.append(_ask(a, self._TITLES))
            with tenant(label=tenants.b):
                seen.append(_ask(b, self._TITLES))
        return seen

    def test_the_default_mode_reads_another_tenants_rows(self, clients, tenants):
        """The control. Each client's cache says its scope is already published, and it was: until
        the other client published on the same backend."""
        assert self._interleave(clients, tenants)[2:] != ['release-a', 'release-b']

    def test_interleaved_scopes_stay_apart(self, clients, tenants):
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            assert self._interleave(clients, tenants) == ['release-a', 'release-b'] * 2

    def test_a_bypass_does_not_reach_the_next_client(self, clients, tenants):
        a, b = clients
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            with tenancy_bypassed():
                assert _ask(a, _COUNT) == 2
            assert _ask(b, _COUNT) == 0
            with tenant(label=tenants.b):
                assert _ask(b, self._TITLES) == 'release-b'

    def test_a_client_still_in_the_default_mode_is_not_read_from(self, clients, tenants):
        """A rollout runs both for a while: the old one still leaves its scope behind."""
        old, new = clients
        with tenancy_bypassed():
            _ask(old, _COUNT)
        with tenant(label=tenants.a):
            _ask(old, _COUNT)
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            assert _ask(new, _COUNT) == 0
            with transaction.atomic(using=new.alias):
                assert _ask(new, _COUNT) == 0

    def test_the_orm_and_atomic(self, clients, tenants):
        a, b = clients
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            with tenant(label=tenants.a), transaction.atomic(using=a.alias):
                Release.objects.using(a.alias).create(title='through-the-pooler')
            with tenant(label=tenants.b):
                assert [r.title for r in Release.objects.using(b.alias)] == ['release-b']
            with tenant(label=tenants.a):
                assert Release.objects.using(b.alias).count() == 2
