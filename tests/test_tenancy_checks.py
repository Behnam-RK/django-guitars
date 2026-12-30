"""Startup validation of the tenancy settings. ``GUITARS_TENANT_ENFORCE`` is read at
*write* time, so a typo would surface as a deep ``ValueError`` long after deploy.
``GUITARS_TENANT_AUTOFILL`` is read via ``bool()``, so ``'False'`` would silently enable it."""

import pytest
from django.apps import apps as django_apps
from django.core.management.commands.migrate import Command as DjangoMigrate
from django.db import connections
from django.test import override_settings

from guitars.tenancy import TenantEnforcement
from guitars.tenancy.checks import (
    AUTOFILL_ID,
    ENFORCE_ID,
    MIGRATE_OVERRIDE_ID,
    POOLED_CURSORS_ID,
    POOLING_ID,
    POOLING_SETTING_ID,
    check_migrate_bypasses_tenancy,
    check_pooled_server_side_cursors,
    check_pooling_leaks_tenant_gucs,
    check_tenancy_settings,
)


def _ids(errors):
    return {error.id for error in errors}


def test_defaults_pass_with_nothing_configured():
    """A project that never sets either setting must not fail its own checks."""
    assert check_tenancy_settings(None) == []


@pytest.mark.parametrize('mode', ['strict', 'audit'])
def test_every_valid_mode_string_passes(mode):
    with override_settings(GUITARS_TENANT_ENFORCE=mode):
        assert check_tenancy_settings(None) == []


@pytest.mark.parametrize('mode', list(TenantEnforcement))
def test_passing_the_enum_itself_passes(mode):
    """Relies on the StrEnum-parity ``__str__`` on Python 3.10 -- the check compares
    ``str(configured)`` against allowed values, and a plain ``(str, Enum)`` without that
    override would yield 'TenantEnforcement.STRICT', failing a project passing the enum."""
    with override_settings(GUITARS_TENANT_ENFORCE=mode):
        assert check_tenancy_settings(None) == []


def test_a_misspelled_mode_is_an_error():
    with override_settings(GUITARS_TENANT_ENFORCE='strcit'):
        errors = check_tenancy_settings(None)

    assert _ids(errors) == {ENFORCE_ID}
    assert 'strcit' in errors[0].msg
    assert "['strict', 'audit']" in errors[0].hint


def test_an_unknown_mode_of_the_right_shape_is_still_an_error():
    with override_settings(GUITARS_TENANT_ENFORCE='warn'):
        assert _ids(check_tenancy_settings(None)) == {ENFORCE_ID}


@pytest.mark.parametrize('value', [True, False])
def test_a_bool_autofill_passes(value):
    with override_settings(GUITARS_TENANT_AUTOFILL=value):
        assert check_tenancy_settings(None) == []


@pytest.mark.parametrize(
    'value',
    [
        pytest.param('False', id='the-dangerous-one'),
        pytest.param('True', id='string-true'),
        pytest.param(0, id='int-zero'),
        pytest.param(1, id='int-one'),
        pytest.param(None, id='none'),
    ],
)
def test_a_non_bool_autofill_is_an_error(value):
    """``'False'`` is the case that motivates the check: non-empty, so ``bool()`` is True."""
    with override_settings(GUITARS_TENANT_AUTOFILL=value):
        errors = check_tenancy_settings(None)

    assert _ids(errors) == {AUTOFILL_ID}
    assert "'False' would read as True" in errors[0].hint


def test_both_settings_can_fail_at_once():
    """Report every problem in one run, rather than one per ``manage.py check`` cycle."""
    with override_settings(GUITARS_TENANT_ENFORCE='nope', GUITARS_TENANT_AUTOFILL='False'):
        assert _ids(check_tenancy_settings(None)) == {ENFORCE_ID, AUTOFILL_ID}


def test_check_ids_are_namespaced_so_they_cannot_collide():
    for check_id in (ENFORCE_ID, AUTOFILL_ID, MIGRATE_OVERRIDE_ID):
        assert check_id.startswith('guitars.tenancy.')


@pytest.mark.parametrize(
    'check', [check_tenancy_settings, check_migrate_bypasses_tenancy], ids=lambda c: c.__name__
)
def test_the_checks_are_registered_with_django(check):
    """Registered, not merely defined -- otherwise ``manage.py check`` never runs them."""
    from django.core.checks import registry

    from guitars.tenancy.testing import register_checks

    register_checks()

    assert check in registry.registry.registered_checks


# ─────────────────── W001: the migrate override must win ────────────────── #
# Only INSTALLED_APPS order decides which `migrate` runs, and losing it is silent: a
# RunPython backfill filtered by tenant_scope updates zero rows but is marked applied.


class TestMigrateOverrideCheck:
    def test_the_harness_configuration_passes(self):
        """`guitars` is first in INSTALLED_APPS here, so its override is the one that runs."""
        assert check_migrate_bypasses_tenancy(None) == []

    def test_a_shadowed_migrate_is_reported(self, monkeypatch):
        """Django's own command standing in for any app that ships a `migrate` of its own."""
        monkeypatch.setattr(
            'django.core.management.load_command_class', lambda *_: DjangoMigrate()
        )

        warnings = check_migrate_bypasses_tenancy(None)

        assert _ids(warnings) == {MIGRATE_OVERRIDE_ID}
        assert 'django.core.management.commands.migrate' in warnings[0].msg
        assert 'INSTALLED_APPS' in warnings[0].hint

    def test_a_subclass_of_the_override_still_passes(self, monkeypatch):
        """Resolved by type, not by app name -- wrapping the override is a supported thing."""
        from guitars.management.commands.migrate import Command as GuitarsMigrate

        class ProjectMigrate(GuitarsMigrate):
            pass

        monkeypatch.setattr(
            'django.core.management.load_command_class', lambda *_: ProjectMigrate()
        )

        assert check_migrate_bypasses_tenancy(None) == []

    def test_silent_when_the_database_layer_is_switched_off(self, monkeypatch):
        """No policies means no filtered backfill, so there is nothing to warn about."""
        monkeypatch.setattr(
            'django.core.management.load_command_class', lambda *_: DjangoMigrate()
        )

        with override_settings(GUITARS_TENANT_POLICIES=False):
            assert check_migrate_bypasses_tenancy(None) == []

    def test_silent_when_the_scoped_apps_have_no_tenanted_model(self, monkeypatch):
        """`manage.py check guitars` must not answer a question about `testapp`."""
        monkeypatch.setattr(
            'django.core.management.load_command_class', lambda *_: DjangoMigrate()
        )

        guitars_app = django_apps.get_app_config('guitars')

        assert check_migrate_bypasses_tenancy([guitars_app]) == []


class TestPoolingCheck:
    """The 'pooled'/'secondary' aliases must stay silent -- see
    ``check_pooling_leaks_tenant_gucs``. ``DATABASES`` is monkeypatched directly, not via
    ``override_settings``, to avoid tripping ``filterwarnings = ["error"]``."""

    def test_the_harness_configuration_passes(self):
        """Confirms `manage.py check` is clean today, `pooled`/`secondary` aliases and all."""
        assert check_pooling_leaks_tenant_gucs(None) == []

    def test_disable_server_side_cursors_is_reported(self, monkeypatch):
        from django.conf import settings as django_settings

        databases = {
            **django_settings.DATABASES,
            'default': {
                **django_settings.DATABASES['default'],
                'DISABLE_SERVER_SIDE_CURSORS': True,
            },
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)

        warnings = check_pooling_leaks_tenant_gucs(None)

        assert _ids(warnings) == {POOLING_ID}
        assert 'default' in warnings[0].msg
        assert 'DISABLE_SERVER_SIDE_CURSORS' in warnings[0].msg
        assert 'GUITARS_TRANSACTION_POOLING' in warnings[0].hint
        assert 'server_reset_query_always' in warnings[0].hint
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            assert check_pooling_leaks_tenant_gucs(None) == []

    def test_options_pool_alone_is_not_reported(self, monkeypatch):
        """Django's own psycopg connection pool -- proven safe by
        test_tenant_scope_is_correct_under_djangos_psycopg_pool -- must not trigger this
        on its own; it is what the 'pooled' harness alias already does."""
        from django.conf import settings as django_settings

        databases = {
            **django_settings.DATABASES,
            'default': {**django_settings.DATABASES['default'], 'OPTIONS': {'pool': True}},
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)

        assert check_pooling_leaks_tenant_gucs(None) == []

    def test_conn_max_age_alone_is_not_reported(self, monkeypatch):
        """Django's own persistent-connection mechanism -- proven safe by the
        fingerprint/marker tests in test_concurrency.py -- must not trigger this alone."""
        from django.conf import settings as django_settings

        databases = {
            **django_settings.DATABASES,
            'default': {**django_settings.DATABASES['default'], 'CONN_MAX_AGE': 60},
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)

        assert check_pooling_leaks_tenant_gucs(None) == []

    def test_silent_when_the_database_layer_is_switched_off(self, monkeypatch):
        from django.conf import settings as django_settings

        databases = {
            **django_settings.DATABASES,
            'default': {
                **django_settings.DATABASES['default'],
                'DISABLE_SERVER_SIDE_CURSORS': True,
            },
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)

        with override_settings(GUITARS_TENANT_POLICIES=False):
            assert check_pooling_leaks_tenant_gucs(None) == []

    def test_silent_when_the_scoped_apps_have_no_tenanted_model(self, monkeypatch):
        from django.conf import settings as django_settings

        databases = {
            **django_settings.DATABASES,
            'default': {
                **django_settings.DATABASES['default'],
                'DISABLE_SERVER_SIDE_CURSORS': True,
            },
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)
        guitars_app = django_apps.get_app_config('guitars')

        assert check_pooling_leaks_tenant_gucs([guitars_app]) == []

    def test_multiple_flagged_aliases_are_all_named(self, monkeypatch):
        from django.conf import settings as django_settings

        databases = {
            alias: {**config, 'DISABLE_SERVER_SIDE_CURSORS': True}
            for alias, config in django_settings.DATABASES.items()
        }
        monkeypatch.setattr(django_settings, 'DATABASES', databases)

        warnings = check_pooling_leaks_tenant_gucs(None)

        assert _ids(warnings) == {POOLING_ID}
        assert 'have' in warnings[0].msg  # plural wording when more than one alias flagged
        for alias in databases:
            assert alias in warnings[0].msg


class TestTransactionPoolingSetting:
    @pytest.mark.parametrize('value', ['', 'False', None, 1])
    def test_a_non_bool_is_an_error(self, value):
        with override_settings(GUITARS_TRANSACTION_POOLING=value):
            assert _ids(check_tenancy_settings(None)) == {POOLING_SETTING_ID}

    @pytest.mark.parametrize('value', [True, False])
    def test_a_bool_passes(self, value):
        with override_settings(GUITARS_TRANSACTION_POOLING=value):
            assert check_tenancy_settings(None) == []


class TestPooledServerSideCursors:
    def test_silent_in_the_default_mode(self):
        assert check_pooled_server_side_cursors(None) == []

    def test_an_alias_that_leaves_them_on_is_named(self, monkeypatch):
        """And a non-PostgreSQL alias, which has none, is not."""
        monkeypatch.setitem(
            connections['default'].settings_dict, 'DISABLE_SERVER_SIDE_CURSORS', True
        )
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            warnings = check_pooled_server_side_cursors(None)

        assert _ids(warnings) == {POOLED_CURSORS_ID}
        assert 'pooled, secondary.' in warnings[0].msg

    def test_silent_when_every_alias_disables_them(self, monkeypatch):
        for alias in ('default', 'secondary', 'pooled'):
            monkeypatch.setitem(
                connections[alias].settings_dict, 'DISABLE_SERVER_SIDE_CURSORS', True
            )
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            assert check_pooled_server_side_cursors(None) == []

    def test_an_explicit_false_declares_a_direct_alias(self, monkeypatch):
        """Only that alias goes quiet. ``None`` declares nothing, so it is still named."""
        for alias, value in (('default', None), ('secondary', False)):
            monkeypatch.setitem(
                connections[alias].settings_dict, 'DISABLE_SERVER_SIDE_CURSORS', value
            )
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            warnings = check_pooled_server_side_cursors(None)

        assert _ids(warnings) == {POOLED_CURSORS_ID}
        assert 'default, pooled.' in warnings[0].msg

    def test_silent_when_the_scoped_apps_have_no_tenanted_model(self):
        guitars_app = django_apps.get_app_config('guitars')
        with override_settings(GUITARS_TRANSACTION_POOLING=True):
            assert check_pooled_server_side_cursors([guitars_app]) == []
