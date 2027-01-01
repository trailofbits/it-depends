import gc
from collections.abc import Iterator
from sqlite3 import ProgrammingError
from unittest import TestCase

import pytest

from it_depends.db import DBPackageCache
from it_depends.dependencies import (
    Dependency,
    DependencyResolver,
    Package,
    PackageCache,
    ResolverAvailability,
    SimpleSpec,
    SourceRepository,
    Version,
    resolver_by_name,
    resolvers,
)


def test_closing_cache_releases_sqlite_connection() -> None:
    cache = DBPackageCache()
    cache.open()
    connection = cache.session.connection().connection.driver_connection
    cache.close()
    try:
        with pytest.raises(ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
    finally:
        connection.close()


def test_source_filtered_versions_and_serialization() -> None:
    with DBPackageCache() as cache:
        pip = Package("requests", "1.0.0", "pip")
        cache.add(pip)
        cache.add(Package("requests", "2.0.0", "npm"))
        assert set(cache.to_obj()) == {"pip:requests", "npm:requests"}
        view = cache.from_source("pip")
        assert list(view.package_versions("requests")) == [pip]
        assert list(view.package_versions("pip:requests")) == [pip]
        assert not list(view.package_versions("npm:requests"))
        assert view.package_full_names() == {"pip:requests"}
        assert set(view.to_obj()["pip:requests"]) == {"1.0.0"}


class TestDB(TestCase):
    def setUp(self) -> None:
        class UnusedResolver(DependencyResolver):
            name: str = "unknown"
            description: str = "Used for testing"

            def is_available(self) -> ResolverAvailability:
                return ResolverAvailability(is_available=False, reason="Unused resolver")

            def can_resolve_from_source(self, repo: SourceRepository) -> bool:  # noqa: ARG002
                return False

            def resolve_from_source(self, repo: SourceRepository, cache: PackageCache | None = None) -> None:
                raise NotImplementedError

            def resolve(self, dependency: Dependency) -> Iterator[Package]:
                raise NotImplementedError

        self.unknown = UnusedResolver
        del UnusedResolver

    def tearDown(self) -> None:
        del self.unknown
        resolvers.cache_clear()
        resolver_by_name.cache_clear()

        gc.collect()
        gc.collect()
        #  remove Unused resolver from Resolvers global set

    def test_db(self) -> None:
        with DBPackageCache() as cache:
            UnusedResolver = self.unknown  # noqa: N806
            pkg = Package(
                name="package",
                version=Version.coerce("1.0.0"),
                source=UnusedResolver(),
                dependencies=(Dependency(package="dep", semantic_version=SimpleSpec(">3.0"), source=UnusedResolver()),),
            )
            cache.add(pkg)
            assert pkg in cache
            assert len(cache) == 1
            # re-adding the package should be a NO-OP
            cache.add(pkg)
            assert len(cache) == 1
            # try adding the package again, but with fewer dependencies:
            smaller_pkg = Package(name="package", version=Version.coerce("1.0.0"), source=UnusedResolver())
            with pytest.raises(ValueError, match=r"Package .* has already been resolved with more dependencies"):
                cache.add(smaller_pkg)


def test_sqlite_cache_treats_underscores_and_percent_as_literals() -> None:
    with DBPackageCache() as cache:
        cache.add(Package("foo_bar", "1.0.0", "pip"))
        cache.add(Package("fooxbar", "2.0.0", "pip"))
        cache.add(Package("foo%bar", "3.0.0", "pip"))

        assert [p.name for p in cache.package_versions("pip:foo_bar")] == ["foo_bar"]
        assert [p.name for p in cache.package_versions("pip:FOO_BAR")] == ["foo_bar"]
        assert [p.name for p in cache.package_versions("pip:foo%bar")] == ["foo%bar"]

        view = cache.from_source("pip")
        assert [p.name for p in view.package_versions("foo_bar")] == ["foo_bar"]
        assert [p.name for p in view.package_versions("FOO_BAR")] == ["foo_bar"]
        assert [p.name for p in view.package_versions("foo%bar")] == ["foo%bar"]

        assert sorted(p.name for p in cache.match("foo%")) == ["foo%bar", "foo_bar", "fooxbar"]
        assert sorted(p.name for p in cache.package_versions("foo%")) == ["foo%bar", "foo_bar", "fooxbar"]


def test_sqlite_cache_inserts_same_version_with_underscore_name() -> None:
    with DBPackageCache() as cache:
        existing = Package("fooxbar", "1.0.0", "pip")
        underscore = Package("foo_bar", "1.0.0", "pip")
        cache.add(existing)

        assert underscore not in cache
        cache.add(underscore)

        assert sorted(p.name for p in cache) == ["foo_bar", "fooxbar"]
        assert [p.name for p in cache.match(Dependency("foo_bar", "pip"))] == ["foo_bar"]

        cache.set_resolved(Dependency("fooxbar", "pip", SimpleSpec("==1.0.0")))
        assert not cache.was_resolved(Dependency("foo_bar", "pip", SimpleSpec("==1.0.0")))
        cache.set_updated(existing, "extra")
        assert not cache.was_updated(underscore, "extra")


def test_sqlite_cache_preserves_npm_case_sensitivity_with_underscores() -> None:
    with DBPackageCache() as cache:
        cache.add(Package("Foo_Bar", "1.0.0", "npm"))
        cache.add(Package("foo_bar", "1.0.0", "npm"))
        cache.add(Package("FooxBar", "1.0.0", "npm"))

        assert sorted(p.name for p in cache) == ["Foo_Bar", "FooxBar", "foo_bar"]
        assert [p.name for p in cache.package_versions("npm:Foo_Bar")] == ["Foo_Bar"]
        assert [p.name for p in cache.package_versions("npm:foo_bar")] == ["foo_bar"]

        view = cache.from_source("npm")
        assert [p.name for p in view.package_versions("Foo_Bar")] == ["Foo_Bar"]
        assert [p.name for p in view.package_versions("foo_bar")] == ["foo_bar"]
