"""psycopg 3's pipeline mode: results, and so failures, arrive after later statements were sent. All
since the last sync is one implicit transaction, and what fails in it undoes a publish before it."""

from __future__ import annotations

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.backends.postgresql.base import ServerBindingCursor
from psycopg import Error as DriverError

from guitars.gucs import guc_name
from guitars.tenancy import tenancy_bypassed, tenant
from tests.conftest import execute, scalar
from tests.testapp.models import Release


_COUNT = f'SELECT count(*) FROM {Release._meta.db_table}'
_IDLE = 0


def _value(sql: str, params: list | None = None) -> object:
    """Fetched without asking for a ``description`` first, which a pipeline does not have yet."""
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchone()[0]


def _published() -> str | None:
    return _value('SELECT current_setting(%s, true)', [guc_name('label')])


def _pipeline():
    return connection.connection.pipeline()


@pytest.fixture(params=[False, True], ids=['default', 'pooled'])
def earlier_scope(request, transactional_db, tenants, settings):
    """Tenant b's scope at session level: published there, or left by another client of a pooler."""
    settings.GUITARS_TRANSACTION_POOLING = request.param
    connection.ensure_connection()
    if request.param:
        connection.connection.execute(
            'SELECT set_config(%s, %s, false)', [guc_name('label'), str(tenants.b.pk)]
        )
    else:
        with tenant(label=tenants.b):
            assert _published() == str(tenants.b.pk)
    yield tenants
    connection.close()


@pytest.mark.parametrize('end', ['COMMIT', 'ROLLBACK'])
def test_a_raw_end_inside_a_pipeline(earlier_scope, end):
    a = str(earlier_scope.a.pk)
    with tenant(label=earlier_scope.a), transaction.atomic():
        assert _published() == a
        with _pipeline():
            execute(end)
            assert _published() == a
            assert _published() == a
        assert _published() == a


def test_a_failure_outside_atomic(earlier_scope):
    """No raw ``COMMIT`` needed: the failure alone reverts what was published in the pipeline."""
    with tenant(label=earlier_scope.a):
        with pytest.raises((DatabaseError, DriverError), match='division by zero'), _pipeline():
            execute('SELECT 1')
            execute('SELECT 1 / 0')

        assert connection.connection.info.transaction_status == _IDLE
        assert _published() == str(earlier_scope.a.pk)
        assert scalar(_COUNT) == 1


def test_a_failure_inside_a_savepoint(earlier_scope):
    with tenant(label=earlier_scope.b), transaction.atomic():
        assert _published() == str(earlier_scope.b.pk)
        with tenant(label=earlier_scope.a):
            with (
                pytest.raises((DatabaseError, DriverError), match='division by zero'),
                transaction.atomic(),
                _pipeline(),
            ):
                execute('SELECT 1 / 0')
            assert _published() == str(earlier_scope.a.pk)
        assert _published() == str(earlier_scope.b.pk)


@pytest.mark.parametrize('in_atomic', [False, True])
def test_each_statement_runs_under_its_own_scope(earlier_scope, in_atomic):
    """Read only at the end, so nothing syncs between a publish and its statement."""
    if in_atomic:
        with transaction.atomic():
            _each_statement_under_its_own_scope(earlier_scope)
    else:
        _each_statement_under_its_own_scope(earlier_scope)
        assert connection.connection.info.transaction_status == _IDLE


def _each_statement_under_its_own_scope(tenants) -> None:
    title = f'SELECT string_agg(title, %s ORDER BY title) FROM {Release._meta.db_table}'
    scopes = [
        (lambda: tenant(label=tenants.a), 'release-a'),
        (lambda: tenant(label=tenants.b), 'release-b'),
        (tenancy_bypassed, 'release-a,release-b'),
        (lambda: tenant(label=None), None),
        (lambda: tenant(label=tenants.a), 'release-a'),
    ]
    with _pipeline():
        cursors = []
        for scope, _ in scopes:
            cursors.append(connection.cursor())
            with scope():
                cursors[-1].execute(title, [','])
        assert [cursor.fetchone()[0] for cursor in cursors] == [seen for _, seen in scopes]


def test_what_a_pipeline_wrote_outside_atomic_is_committed(earlier_scope):
    update = f'UPDATE {Release._meta.db_table} SET title = %s'
    with tenant(label=earlier_scope.a), _pipeline(), connection.cursor() as cursor:
        cursor.execute(update, ['renamed'])
    connection.close()

    with tenancy_bypassed():
        assert set(Release.objects.values_list('title', flat=True)) == {'renamed', 'release-b'}


def test_a_savepoint_is_recovered_inside_a_pipeline(earlier_scope):
    """A publish before its ``ROLLBACK TO`` would be refused, and take the ``ROLLBACK TO`` along."""
    a = str(earlier_scope.a.pk)
    with tenant(label=earlier_scope.a), transaction.atomic(), _pipeline() as pipeline:
        with (
            pytest.raises((DatabaseError, DriverError), match='division by zero'),
            transaction.atomic(),
        ):
            execute('SELECT 1 / 0')
            pipeline.sync()

        assert _published() == a


@pytest.mark.parametrize('separately', [False, True])
def test_the_isolation_level_inside_a_pipeline(earlier_scope, separately):
    level = 'ISOLATION LEVEL SERIALIZABLE'
    with tenant(label=earlier_scope.a), _pipeline():
        for sql in ['BEGIN', f'SET TRANSACTION {level}'] if separately else [f'BEGIN {level}']:
            execute(sql)
        assert _value('SHOW transaction_isolation') == 'serializable'
        assert _published() == str(earlier_scope.a.pk)
        execute('ROLLBACK')


def test_a_failure_does_not_leave_a_statement_half_prepared(earlier_scope):
    """The publish is repeated enough to be prepared. psycopg records the name at once, and does
    not notice that the server skipped it because an earlier statement had failed."""
    driver = connection.connection
    driver.cursor_factory = ServerBindingCursor  # OPTIONS['server_side_binding']
    driver.prepare_threshold = 3
    with tenant(label=earlier_scope.a):
        with pytest.raises((DatabaseError, DriverError), match='division by zero'), _pipeline():
            execute('SELECT 1 / 0')
            for number in range(8):
                execute(f'SELECT {number}')

        assert driver.prepare_threshold == 3
        for _ in range(5):
            assert _published() == str(earlier_scope.a.pk)
