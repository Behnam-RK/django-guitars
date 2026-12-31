"""The publisher on psycopg2, which Django uses only where psycopg 3 is missing: each case runs in
a process that cannot import psycopg 3. psycopg2 counts its own transactions, so after a ``COMMIT``
it did not send it believes one is still open, and starts none for the next ``SET LOCAL``."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from django.db import connection


_SETUP = """
import sys
sys.modules['psycopg'] = None
import django
django.setup()
from django.conf import settings
from django.db import connection, transaction
from django.db.backends.postgresql.psycopg_any import is_psycopg3
from psycopg2 import sql
from guitars.gucs import guc_name
from guitars.tenancy import tenant
assert not is_psycopg3

def execute(statement, params=None):
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return cursor.fetchone()[0] if cursor.description else None

def published():
    return execute('SELECT current_setting(%s, true)', [guc_name('label')])

def in_transaction():
    return connection.connection.info.transaction_status == 2

with tenant(label=2):
    assert published() == '2'
"""


def _run(body: str, **env: str) -> None:
    done = subprocess.run(
        [sys.executable, '-c', _SETUP + body],
        env={**os.environ, 'POSTGRES_DB': connection.settings_dict['NAME'], **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-1500:]


@pytest.mark.parametrize('pooled', [False, True])
@pytest.mark.parametrize(
    'end', ["'COMMIT'", "'ROLLBACK'", "'SELECT 1; COMMIT'", "sql.SQL('COMMIT')"]
)
def test_a_raw_end_inside_atomic_keeps_the_scope(db, end, pooled):
    """And leaves ``atomic()`` in a transaction, as psycopg 3 does, so its rollback still counts."""
    _run(f"""
settings.GUITARS_TRANSACTION_POOLING = {pooled}
connection.set_autocommit(True)
execute('CREATE TEMP TABLE guitars_probe (n int)')
with tenant(label=1):
    with transaction.atomic():
        assert published() == '1'
        execute({end})
        assert published() == '1', published()
        assert published() == '1', published()
        assert in_transaction()
        execute('INSERT INTO guitars_probe VALUES (1)')
        transaction.set_rollback(True)
    assert published() == '1'
assert execute('SELECT count(*) FROM guitars_probe') == 0
""")


def test_the_new_transaction_has_the_configured_isolation_level(db):
    _run("""
connection.close()
connection.settings_dict['OPTIONS']['isolation_level'] = 3  # SERIALIZABLE
with tenant(label=1), transaction.atomic():
    assert execute('SHOW transaction_isolation') == 'serializable'
    execute('COMMIT')
    assert execute('SHOW transaction_isolation') == 'serializable'
    assert published() == '1'
""")


def test_what_comes_right_after_a_raw_end(db):
    """Neither goes through a publish first: ``SET TRANSACTION`` has none, and Django makes a
    server-side cursor before the wrapper runs, which a later driver ``rollback()`` would void."""
    _run("""
with tenant(label=1), transaction.atomic():
    published()
    execute('COMMIT')
    execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
    assert execute('SHOW transaction_isolation') == 'serializable'
    execute('COMMIT')
    with connection.chunked_cursor() as cursor:
        cursor.execute('SELECT current_setting(%s, true)', [guc_name('label')])
        assert cursor.fetchone()[0] == '1'
""")


def test_a_raw_end_with_autocommit_off(db):
    _run("""
connection.set_autocommit(False)
with tenant(label=1):
    published()
    execute('COMMIT')
    assert published() == '1'
    assert in_transaction()
""")


def test_a_transaction_ended_by_hand(db):
    _run("""
by_hand = [
    (lambda: connection.set_autocommit(False), connection.rollback),
    (lambda: execute('BEGIN'), lambda: execute('ROLLBACK')),
]
for begin, end in by_hand:
    with tenant(label=2):
        begin()
    with tenant(label=1):
        assert published() == '1'
        end()
        connection.set_autocommit(True)
        assert not in_transaction()
        assert published() == '1', published()
""")


def test_an_ordinary_block_publishes_once(db):
    _run("""
from django.test.utils import CaptureQueriesContext
with tenant(label=1), CaptureQueriesContext(connection) as queries, transaction.atomic():
    published()
    published()
assert sum('set_config' in query['sql'] for query in queries) == 1
""")
