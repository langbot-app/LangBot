"""Unit tests for persistence database decorators.

Tests cover:
- manager_class decorator registration
- Class attribute setting
- preregistered_managers list population
"""

from __future__ import annotations

import pytest

from langbot.pkg.persistence import database


@pytest.fixture(autouse=True)
def isolate_database_manager_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep decorator tests from mutating the process-wide manager registry."""
    monkeypatch.setattr(database, 'preregistered_managers', list(database.preregistered_managers))


class TestManagerClassDecorator:
    """Tests for manager_class decorator."""

    def test_decorator_sets_name_attribute(self):
        """Test that decorator sets the 'name' attribute on class."""
        database.preregistered_managers.clear()

        @database.manager_class('test_db')
        class TestManager(database.BaseDatabaseManager):
            async def initialize(self):
                pass

        assert TestManager.name == 'test_db'

    def test_decorator_adds_to_preregistered_list(self):
        """Test that decorator adds class to preregistered_managers."""
        database.preregistered_managers.clear()

        @database.manager_class('test_db2')
        class TestManager2(database.BaseDatabaseManager):
            async def initialize(self):
                pass

        assert database.preregistered_managers == [TestManager2]

    def test_decorator_returns_original_class(self):
        """Test that decorator returns the same class."""
        database.preregistered_managers.clear()

        class OriginalClass(database.BaseDatabaseManager):
            async def initialize(self):
                pass

        decorated = database.manager_class('test_db3')(OriginalClass)

        assert decorated is OriginalClass

    def test_multiple_decorators_register_separately(self):
        """Test that multiple decorated classes register separately in order."""
        database.preregistered_managers.clear()

        @database.manager_class('db_a')
        class ManagerA(database.BaseDatabaseManager):
            async def initialize(self):
                pass

        @database.manager_class('db_b')
        class ManagerB(database.BaseDatabaseManager):
            async def initialize(self):
                pass

        assert [mgr.name for mgr in database.preregistered_managers] == ['db_a', 'db_b']
        assert database.preregistered_managers == [ManagerA, ManagerB]

    def test_base_database_manager_has_name_annotation(self):
        """Test that BaseDatabaseManager has name as class annotation."""
        assert 'name' in database.BaseDatabaseManager.__annotations__
