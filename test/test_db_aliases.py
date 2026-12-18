from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
from semantic_version import NpmSpec
from sqlalchemy import create_engine

from it_depends import _cli
from it_depends.cache import PackageRepository
from it_depends.config import Settings
from it_depends.db import Base, DBPackage, DBPackageCache
from it_depends.maintenance import check_maintenance_status
from it_depends.models import AliasedDependency, Dependency, Package
from it_depends.npm import NPMResolver
from it_depends.resolution import resolve

if TYPE_CHECKING:
    from pathlib import Path


def _dependency(*, aliased: bool) -> Dependency:
    if aliased:
        return AliasedDependency("lodash", "babel/core", "npm", NpmSpec("8.1.0"))
    return Dependency("lodash", "npm", NpmSpec("8.1.0"))


def _save_parent(path: Path, dependency: Dependency) -> None:
    with DBPackageCache(path) as cache:
        cache.add(Package("parent", "1.0.0", "pip", [dependency]))


@pytest.mark.parametrize("aliased", [False, True])
@pytest.mark.parametrize("reader", ["mapping", "package", "source", "versions"])
def test_dependency_cache_round_trip(tmp_path: Path, reader: str, *, aliased: bool) -> None:
    path = tmp_path / "cache.sqlite"
    dependency = _dependency(aliased=aliased)
    _save_parent(path, dependency)

    with DBPackageCache(path) as cache:
        if reader == "mapping":
            restored = cache.session.query(DBPackage).one().dependencies["lodash"]
        elif reader == "package":
            restored = next(iter(cache.session.query(DBPackage).one().to_package().dependencies))
        elif reader == "source":
            restored = next(iter(next(iter(cache.from_source("pip"))).dependencies))
        else:
            restored = next(iter(next(cache.package_versions("pip:parent")).dependencies))

    assert type(restored) is type(dependency)
    assert restored == dependency
    assert restored.package == "lodash"
    assert restored.source == "npm"
    assert str(restored.semantic_version) == "8.1.0"


def test_cache_updates_an_alias_target(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    original = _dependency(aliased=True)
    _save_parent(path, original)
    with DBPackageCache(path) as cache:
        cache.set_resolved(original)
    replacement = AliasedDependency("lodash", "example/widget", "npm", NpmSpec("8.1.0"))
    _save_parent(path, replacement)
    with DBPackageCache(path) as cache:
        assert next(iter(cache)).dependencies == frozenset([replacement])
        assert cache.was_resolved(original)
        assert not cache.was_resolved(replacement)
        assert not cache.was_resolved(_dependency(aliased=False))


def test_resolution_keeps_targets_separate_across_reopens(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    cases = (
        (_dependency(aliased=True), "@babel/core", "first-leaf"),
        (AliasedDependency("lodash", "example/widget", "npm", NpmSpec("8.1.0")), "@example/widget", "second-leaf"),
        (AliasedDependency("lodash", "example/w_dget", "npm", NpmSpec("8.1.0")), "@example/w_dget", "third-leaf"),
        (_dependency(aliased=False), "lodash", "plain-leaf"),
    )
    for cached in (False, True):
        for dependency, target, leaf in cases:
            parent = Package("parent", "1.0.0", "npm", [dependency])
            with (
                DBPackageCache(path) as cache,
                patch("it_depends.resolution.resolvers", return_value=()),
                patch.object(NPMResolver, "_tool_path", "npm"),
                patch("it_depends.npm.run_command") as command,
            ):
                command.return_value.stdout = json.dumps(
                    {"name": target, "version": "8.1.0", "dependencies": {leaf: "1.0.0"}}
                )
                assert cache.was_resolved(dependency) is cached
                assert bool(list(cache.match(dependency))) is cached
                result = resolve(parent, cache=cache, depth_limit=1, max_workers=1)
                if cached:
                    command.assert_not_called()
                else:
                    command.assert_called_once()
                    assert command.call_args.args[0][3] == f"{target}@8.1.0"
                child = next(result.package_versions("npm:lodash"))
                assert {d.package for d in child.dependencies} == {leaf}
                assert child.name == dependency.package
                assert str(child.version) == "8.1.0"
                assert child.to_obj()["version"] == "8.1.0"
                assert child in cache
                assert next(cache.match(child)).dependencies == child.dependencies
                if leaf == "first-leaf":
                    cache.set_updated(child, "extra")
                assert cache.was_updated(child, "extra") == (leaf == "first-leaf")
                assert cache.updated_by(child) == ({"extra"} if leaf == "first-leaf" else set())


def test_non_npm_cache_keeps_case_insensitive_matches(tmp_path: Path) -> None:
    dependency = Dependency("flask", "pip")
    with DBPackageCache(tmp_path / "cache.sqlite") as cache:
        package = Package("Flask", "1.0.0", "pip")
        cache.add(package)
        cache.set_resolved(dependency)
        assert cache.was_resolved(dependency)
        assert list(cache.match(dependency)) == [package]
        assert list(cache.match(AliasedDependency("flask", "other", "pip"))) == [package]


def test_alias_range_matches_only_its_cached_versions(tmp_path: Path) -> None:
    dependency = AliasedDependency("lodash", "example/widget", "npm", NpmSpec("^8"))
    with (
        patch.object(NPMResolver, "_tool_path", "npm"),
        patch("it_depends.npm.run_command") as command,
    ):
        command.return_value.stdout = json.dumps(
            [{"name": "@example/widget", "version": v} for v in ("8.1.0", "8.2.0")]
        )
        packages = list(NPMResolver().resolve(dependency))
    with DBPackageCache(tmp_path / "cache.sqlite") as cache:
        cache.extend(packages)
        assert {str(p.version) for p in cache.match(dependency)} == {"8.1.0", "8.2.0"}
        assert not list(cache.match(_dependency(aliased=True)))
        assert not list(cache.match(_dependency(aliased=False)))
    with DBPackageCache(tmp_path / "cache.sqlite") as cache:
        record = cache.session.query(DBPackage).order_by(DBPackage.version_str).first()
        assert str(record.version) == "8.1.0"
        record.version = "8.3.0"
        cache.session.commit()
    with DBPackageCache(tmp_path / "cache.sqlite") as cache:
        assert {str(p.version) for p in cache.match(dependency)} == {"8.2.0", "8.3.0"}
        for package in cache.match(dependency):
            restored = package.to_dependency()
            assert isinstance(restored, AliasedDependency)
            assert restored.alias_name == dependency.alias_name


@pytest.mark.parametrize("aliased", [False, True])
def test_reopened_dependency_uses_the_registry_target(tmp_path: Path, *, aliased: bool) -> None:
    path = tmp_path / "cache.sqlite"
    _save_parent(path, _dependency(aliased=aliased))
    with DBPackageCache(path) as cache:
        dependency = next(iter(next(iter(cache)).dependencies))
    target = "@babel/core" if aliased else "lodash"
    with (
        patch.object(NPMResolver, "_tool_path", "npm"),
        patch("it_depends.npm.run_command") as command,
    ):
        command.return_value.stdout = json.dumps({"name": target, "version": "8.1.0"})
        packages = list(NPMResolver().resolve(dependency))
    assert command.call_args.args[0][3] == f"{target}@8.1.0"
    assert [package.name for package in packages] == ["lodash"]


@pytest.mark.parametrize("aliased", [False, True])
def test_reopened_cache_maintenance_uses_the_registry_target(tmp_path: Path, *, aliased: bool) -> None:
    path = tmp_path / "cache.sqlite"
    _save_parent(path, _dependency(aliased=aliased))
    with DBPackageCache(path) as cache:
        cache.add(Package("lodash", "8.1.0", "npm"))
        repo = PackageRepository()
        repo.extend(cache)
    with patch("it_depends.maintenance.requests.get") as get:
        get.side_effect = [
            Mock(json=Mock(return_value={"info": {"project_urls": {}}})),
            Mock(json=Mock(return_value={"repository": "https://github.com/example/widget"})),
            Mock(json=Mock(return_value=[{"commit": {"committer": {"date": "2020-01-01T00:00:00Z"}}}])),
        ]
        check_maintenance_status(repo, github_token="")
    target = "%40babel%2Fcore" if aliased else "lodash"
    assert get.call_args_list[1].args[0] == f"https://registry.npmjs.org/{target}"
    package = next(repo.package_versions("npm:lodash"))
    assert package.name == "lodash"
    assert package.maintenance_info is not None
    assert package.maintenance_info.repository_url == "https://github.com/example/widget"
    assert package.maintenance_info.error is None


def _legacy_cache(path: Path, source: str) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """
            CREATE TABLE packages (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                version VARCHAR NOT NULL, source VARCHAR NOT NULL);
            CREATE TABLE dependencies (id INTEGER PRIMARY KEY, from_package_id INTEGER,
                source VARCHAR NOT NULL, package VARCHAR NOT NULL, semantic_version VARCHAR);
            CREATE TABLE resolutions (id INTEGER PRIMARY KEY, package VARCHAR NOT NULL,
                version VARCHAR, source VARCHAR);
            CREATE TABLE updated (id INTEGER PRIMARY KEY, package VARCHAR NOT NULL,
                version VARCHAR, source VARCHAR, resolver VARCHAR);
            """
        )
        connection.execute("INSERT INTO packages VALUES (1, 'parent', '1.0.0', ?)", (source,))
        connection.execute("INSERT INTO dependencies VALUES (1, 1, ?, 'widget', '1.0.0')", (source,))
        connection.execute("INSERT INTO resolutions VALUES (1, 'widget', '1.0.0', ?)", (source,))
        connection.execute("INSERT INTO updated VALUES (1, 'parent', '1.0.0', ?, ?)", (source, source))
        connection.commit()


def test_legacy_non_npm_cache_keeps_ordinary_data(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    _legacy_cache(path, "pip")
    with DBPackageCache(path) as cache:
        parent = next(iter(cache))
        dependency = next(iter(parent.dependencies))
        assert type(dependency) is Dependency
        assert dependency.package == "widget"
        assert cache.was_resolved(dependency)
        assert cache.updated_by(parent) == frozenset(["pip"])
    _save_parent(path, _dependency(aliased=True))
    with DBPackageCache(path) as cache:
        assert isinstance(next(iter(next(iter(cache)).dependencies)), AliasedDependency)


@pytest.mark.parametrize("table", ["packages", "dependencies", "resolutions", "updated"])
def test_legacy_npm_cache_requires_explicit_rebuild(tmp_path: Path, table: str) -> None:
    path = tmp_path / "cache.sqlite"
    _legacy_cache(path, "pip")
    with closing(sqlite3.connect(path)) as connection:
        # The table is selected only from the fixed parameter list above.
        connection.execute(f"UPDATE {table} SET source = 'npm'")  # noqa: S608
        connection.commit()
    original = path.read_bytes()
    cache = DBPackageCache(path)
    with pytest.raises(ValueError, match="--clear-cache"):
        cache.open()
    assert cache.session is None
    assert path.read_bytes() == original
    settings = Settings(_cli_parse_args=["--clear-cache", "--database", str(path), "npm:widget"])
    _cli._clear_cache(settings)  # noqa: SLF001
    _save_parent(path, _dependency(aliased=True))
    with DBPackageCache(path) as rebuilt:
        assert isinstance(next(iter(next(iter(rebuilt)).dependencies)), AliasedDependency)


def test_unrelated_database_is_not_modified(tmp_path: Path) -> None:
    path = tmp_path / "other.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE notes (value TEXT)")
        connection.execute("INSERT INTO notes VALUES ('keep this')")
        connection.commit()
    original = path.read_bytes()
    with pytest.raises(ValueError, match="--database"):
        DBPackageCache(path).open()
    assert path.read_bytes() == original


def test_concurrent_legacy_cache_open(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    _legacy_cache(path, "pip")

    def read_parent() -> str:
        with DBPackageCache(path) as cache:
            return next(iter(cache)).name

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(read_parent) for _ in range(2)]
        assert [future.result() for future in futures] == ["parent", "parent"]


def test_failed_legacy_upgrade_rolls_back(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    _legacy_cache(path, "pip")
    original = path.read_bytes()
    with (
        patch.object(Base.metadata, "create_all", side_effect=RuntimeError("interrupted upgrade")),
        pytest.raises(RuntimeError, match="interrupted upgrade"),
    ):
        DBPackageCache(path).open()
    assert path.read_bytes() == original
    with DBPackageCache(path) as cache:
        assert next(iter(cache)).name == "parent"


def test_current_cache_can_be_read_without_write_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cache.sqlite"
    dependency = _dependency(aliased=True)
    _save_parent(path, dependency)
    engine = create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true")
    monkeypatch.setattr("it_depends.db.create_engine", lambda _url: engine)
    with DBPackageCache(path) as cache:
        assert next(iter(cache)).dependencies == frozenset([dependency])
