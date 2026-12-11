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
    _save_parent(path, _dependency(aliased=True))
    replacement = AliasedDependency("lodash", "example/widget", "npm", NpmSpec("8.1.0"))
    _save_parent(path, replacement)
    with DBPackageCache(path) as cache:
        assert next(iter(cache)).dependencies == frozenset([replacement])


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
