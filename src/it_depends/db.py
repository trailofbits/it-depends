"""Database models and package cache implementations."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

if TYPE_CHECKING:
    from semantic_version import Version
    from semantic_version.base import BaseSpec as SemanticVersion
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    inspect,
    select,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, reconstructor, relationship, sessionmaker

from .dependencies import (
    AliasedDependency,
    Dependency,
    Package,
    PackageCache,
    resolver_by_name,
)

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import InstrumentedAttribute, Session

    from .dependencies import DependencyResolver
    from .go import GoVersion
from .it_depends import APP_DIRS

DEFAULT_DB_PATH = Path(APP_DIRS.user_cache_dir) / "dependencies.sqlite"


class Base(DeclarativeBase):
    """Base class for all database models."""


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcard characters so a value is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _match_name(
    column: ColumnElement[str] | InstrumentedAttribute[str], name: str, source: str | None
) -> ColumnElement[bool]:
    """Match package names literally when a source is specified, preserving npm case sensitivity."""
    if source == "npm":
        return column == name
    if source is not None:
        return column.like(_escape_like(name), escape="\\")
    return column.like(name)


def _cache_version(item: Package | Dependency) -> str:
    """Keep the logical name and qualify npm alias versions using npm's own declaration syntax."""
    version = str(item.version if isinstance(item, Package) else item.semantic_version)
    if item.source == "npm" and isinstance(item, (Package, AliasedDependency)) and item.alias_name is not None:
        return f"npm:@{item.alias_name}@{version}"
    return version


class Resolution(Base):
    """Database model for package resolutions."""

    __tablename__ = "resolutions"

    id = Column(Integer, primary_key=True)
    package: Mapped[str] = mapped_column(String, nullable=False)
    version = Column(String, nullable=True)
    source = Column(String, nullable=True)

    __table_args__ = (UniqueConstraint("package", "version", "source", name="resolution_unique_constraint"),)


class Updated(Base):
    """Database model for package updates."""

    __tablename__ = "updated"

    id = Column(Integer, primary_key=True)
    package: Mapped[str] = mapped_column(String, nullable=False)
    version = Column(String, nullable=True)
    source = Column(String, nullable=True)
    resolver = Column(String, nullable=True)

    __table_args__ = (UniqueConstraint("package", "version", "source", "resolver", name="updated_unique_constraint"),)


class DBDependency(Base, Dependency):
    """Database model for dependencies."""

    __tablename__ = "dependencies"

    id = Column(Integer, primary_key=True)
    from_package_id = Column(Integer, ForeignKey("packages.id"))
    from_package = relationship("DBPackage", back_populates="raw_dependencies")
    source: Mapped[str] = mapped_column(String, nullable=False)
    package: Mapped[str] = mapped_column(String, nullable=False)
    semantic_version_string: Mapped[str | None] = mapped_column("semantic_version", String, nullable=True)
    alias_name: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "from_package_id",
            "package",
            "semantic_version",
            name="dependency_unique_constraint",
        ),
    )

    def __init__(self, package: DBPackage, dep: Dependency) -> None:
        """Initialize a database dependency from a package and dependency."""
        # We intentionally skip calling super().__init__()
        self.from_package_id = package.id
        self.source = dep.source
        self.package = dep.package
        self.semantic_version_string = str(dep.semantic_version)
        self.alias_name = dep.alias_name if isinstance(dep, AliasedDependency) else None

    def to_dependency(self) -> Dependency:
        """Restore the dependency without losing its registry alias target."""
        if self.alias_name is not None:
            return AliasedDependency(
                package=self.package,
                alias_name=self.alias_name,
                source=self.source,
                semantic_version=self.semantic_version,
            )
        return Dependency(
            package=self.package,
            source=self.source,
            semantic_version=self.semantic_version,
        )

    @hybrid_property
    def semantic_version(self) -> SemanticVersion:
        """Get the semantic version of the dependency."""
        resolver = resolver_by_name(self.source)
        if self.semantic_version_string is None:
            msg = f"Missing version constraint for {self.source}:{self.package}"
            raise ValueError(msg)
        return resolver.parse_spec(self.semantic_version_string)

    @semantic_version.setter
    def semantic_version(self, value: SemanticVersion | str) -> None:
        """Set the semantic version of the dependency."""
        self.semantic_version_string = str(value)


class DependencyMapping:
    """Mapping of dependencies for a package."""

    def __init__(self, package: DBPackage) -> None:
        """Initialize dependency mapping for a package."""
        super().__init__()
        self._deps: dict[str, Dependency] = {dep.package: dep.to_dependency() for dep in package.raw_dependencies}

    def items(self) -> Iterator[tuple[str, Dependency]]:
        """Return iterator over (name, dependency) pairs."""
        yield from self._deps.items()

    def keys(self) -> Iterable[str]:
        """Return iterator over dependency names."""
        return self._deps.keys()

    def values(self) -> Iterable[Dependency]:
        """Return iterator over dependencies."""
        return self._deps.values()

    def __setitem__(self, dep_name: str, dep: Dependency) -> None:
        """Set a dependency by name."""
        self._deps[dep_name] = dep

    def __delitem__(self, dep_name: str) -> None:
        """Delete a dependency by name."""
        del self._deps[dep_name]

    def __getitem__(self, package_name: str) -> Dependency:
        """Get a dependency by name."""
        return self._deps[package_name]

    def __len__(self) -> int:
        """Return the number of dependencies."""
        return len(self._deps)

    def __iter__(self) -> Iterator[str]:
        """Return iterator over dependency names."""
        return iter(self._deps)

    def __eq__(self, other: object) -> bool:
        """Compare with another dependency collection."""
        if isinstance(other, DependencyMapping):
            return self._deps == other._deps
        if isinstance(other, frozenset):
            return frozenset(self._deps.values()) == other
        return NotImplemented

    def __hash__(self) -> int:
        """Compute hash for dependency mapping."""
        return hash(frozenset(self._deps.values()))


class DBPackage(Base, Package):
    """Database model for packages."""

    __tablename__ = "packages"

    id = Column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    version_str: Mapped[str] = mapped_column("version", String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (UniqueConstraint("name", "version", "source", name="package_unique_constraint"),)

    raw_dependencies = relationship(
        "DBDependency",
        back_populates="from_package",
        cascade="all, delete, delete-orphan",
    )

    def __init__(self, package: Package) -> None:
        """Initialize a database package from a package."""
        # We intentionally skip calling super().__init__()
        self.name = package.name
        self.alias_name = package.alias_name if package.source == "npm" else None
        self.version_str = _cache_version(package)
        self.source = package.source

    @property
    def resolver(self) -> DependencyResolver:
        """Get the resolver for this package."""
        return resolver_by_name(self.source)

    @staticmethod
    def from_package(package: Package, session: Any) -> DBPackage:  # noqa: ANN401
        """Create a DBPackage from a Package and add to session."""
        if not isinstance(package, DBPackage):
            dep_pkg = package
            package = DBPackage(package)
            session.add(package)
            session.flush()
            session.add_all([DBDependency(package, dep) for dep in dep_pkg.dependencies])
        else:
            session.add(package)
        return package

    def to_package(self) -> Package:
        """Convert to a Package object."""
        package = Package(
            source=self.source,
            name=self.name,
            version=self.version,
            dependencies=(dep.to_dependency() for dep in self.raw_dependencies),
        )
        package.alias_name = self.alias_name
        return package

    @reconstructor
    def _load_alias(self) -> None:
        """Restore the registry target when SQLAlchemy loads a package without calling __init__."""
        self.alias_name = None
        if self.source == "npm" and self.version_str.startswith("npm:@"):
            self.alias_name = self.version_str.removeprefix("npm:@").rsplit("@", 1)[0]

    @property
    def version(self) -> Version | GoVersion:
        """Get the version of the package."""
        version = self.version_str.rsplit("@", 1)[1] if self.alias_name is not None else self.version_str
        return self.resolver.parse_version(version)

    @version.setter
    def version(self, new_version: Version | GoVersion | str) -> None:
        """Set the version of the package."""
        self.version_str = f"npm:@{self.alias_name}@{new_version}" if self.alias_name is not None else str(new_version)

    # ORM rows expose keyed lookups. to_package() restores the public frozenset.
    @property
    def dependencies(self) -> DependencyMapping:  # ty: ignore[incompatible-property-override]
        """Get the dependencies of the package."""
        return DependencyMapping(self)


def _package_versions(session: Session, package_full_name: str, *, source: str | None = None) -> Iterator[Package]:
    """Get versions by full or unqualified name, optionally filtered by source."""
    query = session.query(DBPackage)
    if source is not None:
        query = query.filter(DBPackage.source.like(source))
    name = package_full_name
    if ":" in package_full_name:
        source, name = package_full_name.split(":", 1)
        query = query.filter(DBPackage.source == source)
    for package in query.filter(_match_name(DBPackage.name, name, source)):
        yield package.to_package()


def _package_full_names(session: Session, *, source: str | None = None) -> frozenset[str]:
    """Get distinct qualified package names, optionally filtered by source."""
    rows = session.query(DBPackage.source, DBPackage.name)
    if source is not None:
        rows = rows.filter(DBPackage.source.like(source))
    return frozenset(f"{origin}:{name}" for origin, name in rows.distinct())


class SourceFilteredPackageCache(PackageCache):
    """Package cache filtered by source."""

    def __init__(self, source: str | None, parent: DBPackageCache) -> None:
        """Initialize source-filtered package cache."""
        super().__init__()
        self.source: str | None = source
        self.parent: DBPackageCache = parent

    def open(self) -> None:
        """Open the cache."""
        self.parent.open()

    def close(self) -> None:
        """Close the cache."""
        self.parent.close()

    def __len__(self) -> int:
        """Return the number of packages in the cache."""
        return int(self.parent.session.query(DBPackage).filter(DBPackage.source.like(self.source)).count())

    def __iter__(self) -> Iterator[Package]:
        """Return iterator over packages in the cache."""
        yield from [
            p.to_package()
            for p in self.parent.session.query(DBPackage).filter(DBPackage.source.like(self.source)).all()
        ]

    def was_resolved(self, dependency: Dependency) -> bool:
        """Check if a dependency was resolved."""
        return self.parent.was_resolved(dependency)

    def set_resolved(self, dependency: Dependency) -> None:
        """Mark a dependency as resolved."""
        self.parent.set_resolved(dependency)

    def from_source(self, source: str | None) -> PackageCache:
        """Get a package cache filtered by source."""
        return SourceFilteredPackageCache(source, self.parent)

    def package_versions(self, package_full_name: str) -> Iterator[Package]:
        """Get versions by full or unqualified name within this source."""
        return _package_versions(self.parent.session, package_full_name, source=self.source)

    def package_full_names(self) -> frozenset[str]:
        """Get qualified package names within this source."""
        return _package_full_names(self.parent.session, source=self.source)

    def __contains__(self, pkg: object) -> bool:
        """Check if package exists in this source-filtered cache."""
        if not isinstance(pkg, Package):
            return False
        if self.source is not None and pkg.source != self.source:
            return False
        return pkg in self.parent

    def match(self, to_match: str | Package | Dependency) -> Iterator[Package]:
        """Match packages against a pattern."""
        return self.parent.match(to_match)

    def add(self, package: Package) -> None:
        """Add a package to the cache."""
        return self.parent.add(package)

    def set_updated(self, package: Package, resolver: str) -> None:
        """Mark a package as updated by a resolver."""
        return self.parent.set_updated(package, resolver)

    def was_updated(self, package: Package, resolver: str) -> bool:
        """Check if a package was updated by a resolver."""
        return self.parent.was_updated(package, resolver)

    def updated_by(self, package: Package) -> frozenset[str]:
        """Get all resolvers that updated a package."""
        return self.parent.updated_by(package)


class DBPackageCache(PackageCache):
    """Database-backed package cache."""

    def __init__(self, db: str | Path = ":memory:") -> None:
        """Initialize database package cache."""
        super().__init__()
        if db == ":memory:":
            db = "sqlite:///:memory:"
        elif db == "sqlite:///:memory:":
            pass
        elif isinstance(db, str):
            db = db.removeprefix("sqlite:///")
            db = Path(db)
        if isinstance(db, Path):
            db.parent.mkdir(parents=True, exist_ok=True)
            db = f"sqlite:///{db.absolute()!s}?check_same_thread=False"
        self.db: str = db
        self._session: Any = None

    def open(self) -> None:
        """Open the database connection."""
        db = create_engine(self.db) if isinstance(self.db, str) else self.db
        try:
            self._prepare_schema(db)
        except BaseException:
            db.dispose()
            raise
        self._session = sessionmaker(bind=db)()

    @staticmethod
    def _prepare_schema(db: Engine) -> None:
        """Upgrade known ordinary caches, requiring a rebuild for lost npm provenance."""
        expected_tables = set(Base.metadata.tables)
        with db.connect() as connection:
            schema = inspect(connection)
            tables = set(schema.get_table_names())
            if expected_tables <= tables and "alias_name" in {
                column["name"] for column in schema.get_columns("dependencies")
            }:
                return
            connection.rollback()
            # Serialize schema inspection and modification across concurrent openers.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            schema = inspect(connection)
            tables = set(schema.get_table_names())
            if tables:
                if not expected_tables <= tables or any(
                    {column.name for column in table.columns if column.name != "alias_name"}
                    - {column["name"] for column in schema.get_columns(table.name)}
                    for table in Base.metadata.sorted_tables
                ):
                    msg = "Unrecognized dependency cache schema; choose a new --database path."
                    raise ValueError(msg)
                if "alias_name" not in {column["name"] for column in schema.get_columns("dependencies")}:
                    if any(
                        connection.execute(select(table.c.id).where(table.c.source == "npm").limit(1)).first()
                        for table in Base.metadata.sorted_tables
                    ):
                        msg = (
                            "This legacy cache contains npm records without alias provenance. "
                            "Rerun with --clear-cache to rebuild it, or choose a new --database path "
                            "to retain the existing file."
                        )
                        raise ValueError(msg)
                    connection.exec_driver_sql("ALTER TABLE dependencies ADD COLUMN alias_name VARCHAR")
            Base.metadata.create_all(connection)
            connection.commit()

    def close(self) -> None:
        """Close the database connection."""
        if self._session is not None:
            engine = self._session.get_bind()
            self._session.close()
            engine.dispose()
        self._session = None

    @property
    def session(self) -> Any:  # noqa: ANN401
        """Get the database session."""
        return self._session

    def add(self, package: Package) -> None:
        """Add a package to the cache."""
        self.extend((package,))

    def extend(self, packages: Iterable[Package]) -> None:
        """Add multiple packages to the cache."""
        for package in packages:
            db_packages = list(self._make_query(package, source=package.source).all())
            if db_packages:
                db_existing = db_packages[0]
                existing = db_existing.to_package()
                if len(existing.dependencies) > len(package.dependencies):
                    msg = f"Package {package!s} has already been resolved with more dependencies: {existing!s}"
                    raise ValueError(msg)
                if existing.dependencies != package.dependencies:
                    db_existing.raw_dependencies.clear()
                    self.session.flush()
                    db_existing.raw_dependencies = [DBDependency(db_existing, dep) for dep in package.dependencies]
                    self.session.commit()
                continue
            if isinstance(package, DBPackage):
                self.session.add(package)
            else:
                _ = DBPackage.from_package(package, self.session)
        self.session.commit()

    def __len__(self) -> int:
        """Return the number of packages in the cache."""
        return int(self.session.query(DBPackage).count())

    def __iter__(self) -> Iterator[Package]:
        """Return iterator over packages in the cache."""
        yield from [p.to_package() for p in self.session.query(DBPackage).all()]

    def __contains__(self, pkg: object) -> bool:
        """Check if package exists in this cache."""
        if not isinstance(pkg, Package):
            return False
        count: int = self._make_query(pkg, source=pkg.source).limit(1).count()
        return count > 0

    def from_source(self, source: str | None) -> SourceFilteredPackageCache:
        """Get a package cache filtered by source."""
        return SourceFilteredPackageCache(source, self)

    def package_versions(self, package_full_name: str) -> Iterator[Package]:
        """Get versions by full or unqualified name."""
        return _package_versions(self.session, package_full_name)

    def package_full_names(self) -> frozenset[str]:
        """Get distinct qualified package names."""
        return _package_full_names(self.session)

    def _make_query(self, to_match: str | Package, source: str | None = None) -> Any:  # noqa: ANN401
        """Create a database query for matching packages."""
        if source is None and isinstance(to_match, Package):
            source = to_match.source
        if source is not None:
            filters: tuple[Any, ...] = (DBPackage.source.like(source),)
        else:
            filters = ()
        if isinstance(to_match, Package):
            return self.session.query(DBPackage).filter(
                _match_name(DBPackage.name, to_match.name, source),
                DBPackage.version_str == _cache_version(to_match),
                *filters,
            )
        return self.session.query(DBPackage).filter(_match_name(DBPackage.name, to_match, source), *filters)

    def match(self, to_match: str | Package | Dependency) -> Iterator[Package]:
        """Match packages against a pattern."""
        if isinstance(to_match, Dependency):
            alias_name = (
                to_match.alias_name if to_match.source == "npm" and isinstance(to_match, AliasedDependency) else None
            )
            for package in self._make_query(to_match.package, source=to_match.source):
                if package.alias_name == alias_name and package.version in to_match.semantic_version:
                    yield package.to_package()
        else:
            source: str | None = to_match.source if isinstance(to_match, Package) else None
            # we intentionally build a list before yielding so that we don't keep the session query lingering
            yield from [package.to_package() for package in self._make_query(to_match, source=source).all()]

    def was_resolved(self, dependency: Dependency) -> bool:
        """Check if a dependency was resolved."""
        count: int = (
            self.session.query(Resolution)
            .filter(
                _match_name(Resolution.package, dependency.package, dependency.source),
                Resolution.version == _cache_version(dependency),
                Resolution.source.like(dependency.source),
            )
            .limit(1)
            .count()
        )
        return count > 0

    def set_resolved(self, dependency: Dependency) -> None:
        """Mark a dependency as resolved."""
        if self.was_resolved(dependency):
            return
        self.session.add(
            Resolution(
                package=dependency.package,
                version=_cache_version(dependency),
                source=dependency.source,
            )
        )
        self.session.commit()

    def updated_by(self, package: Package) -> frozenset[str]:
        """Get all resolvers that updated a package."""
        return frozenset(
            u.resolver
            for u in self.session.query(Updated).filter(
                Updated.source.like(package.source),
                _match_name(Updated.package, package.name, package.source),
                Updated.version == _cache_version(package),
            )
        )

    def was_updated(self, package: Package, resolver: str) -> bool:
        """Check if a package was updated by a resolver."""
        if package.source == resolver:
            return True
        count: int = (
            self.session.query(Updated)
            .filter(
                Updated.source.like(package.source),
                _match_name(Updated.package, package.name, package.source),
                Updated.version == _cache_version(package),
                Updated.resolver.like(resolver),
            )
            .limit(1)
            .count()
        )
        return count > 0

    def set_updated(self, package: Package, resolver: str) -> None:
        """Mark a package as updated by a resolver."""
        if self.was_updated(package, resolver):
            return
        self.session.add(
            Updated(
                package=package.name,
                version=_cache_version(package),
                source=package.source,
                resolver=resolver,
            )
        )
        self.session.commit()
