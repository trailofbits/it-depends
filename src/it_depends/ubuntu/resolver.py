"""Ubuntu package dependency resolver module."""

from __future__ import annotations

import re
import subprocess
from functools import lru_cache
from typing import TYPE_CHECKING, cast

from it_depends._exec import resolve_executable
from it_depends.dependencies import (
    Dependency,
    DependencyResolver,
    Package,
    PackageCache,
    ResolverAvailability,
    SimpleSpec,
    SourcePackage,
    SourceRepository,
    Version,
)
from it_depends.native import get_native_dependencies
from it_depends.reporting import Severity, diagnostic
from it_depends.ubuntu.apt import file_to_packages
from it_depends.ubuntu.docker import run_command

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


# Constants
APT_RETURN_CODE_PACKAGE_NOT_FOUND = 100


def _sanitize_version(version: str) -> str:
    """Clean Debian version suffixes that produce invalid semver identifiers.

    Version.coerce treats '+' as a build metadata separator and '.' as an
    identifier delimiter. Debian suffixes like '+ds.', '+dfsg.', or multiple
    '+' segments (e.g. '+ds.+really1.0') can produce empty identifiers after
    splitting. Strip trailing dots and collapse runs of dots to prevent this.
    """
    version = re.sub(r"\.+", ".", version).rstrip(".")
    if "+" in version:
        base, build = version.split("+", maxsplit=1)
        build = ".".join(part for part in build.replace("+", ".").split(".") if part)
        return f"{base}+{build}" if build else base
    return version


_epoch_re = re.compile(r"\d+:")


def _clean_dep_version(raw: str | None) -> str:
    """Clean a dependency version spec from apt output for use with SimpleSpec.

    Handles None (no constraint), Debian tilde pre-release markers,
    epoch prefixes, and revision suffixes.
    """
    if raw is None:
        return "*"
    version = raw.split("~", maxsplit=1)[0]
    version = version.split("-", maxsplit=1)[0]
    version = version.replace(" ", "")
    return _epoch_re.sub("", version)


class UbuntuResolver(DependencyResolver):
    """Expands dependencies based upon Ubuntu package dependencies."""

    name = "ubuntu"
    description = "expands dependencies based upon Ubuntu package dependencies"
    _tool_path: str | None = None

    _pattern = re.compile(r" *(?P<package>[^ ]*)( *\((?P<version>.*)\))? *")
    _ubuntu_version = re.compile("([0-9]+:)*(?P<version>[^-]*)(-.*)*")

    @property
    def tool_path(self) -> str:
        """Resolve and cache the path to the docker executable."""
        if self._tool_path is None:
            self._tool_path = resolve_executable("docker")
        return self._tool_path

    @staticmethod
    @lru_cache(maxsize=2048)
    def ubuntu_packages(package_name: str) -> Iterable[Package]:
        """Iterate over all of the package versions available for a package name."""
        # Parses the dependencies of dependency.package out of the `apt show` command
        diagnostic(Severity.DEBUG, __name__, "Running `apt show -a %s`", package_name)
        try:
            contents = run_command("apt", "show", "-a", package_name).decode("utf8")
        except subprocess.CalledProcessError as e:
            if e.returncode == APT_RETURN_CODE_PACKAGE_NOT_FOUND:
                contents = ""
            else:
                raise

        # Possibly means that the package does not appear ubuntu with the exact name
        if not contents:
            diagnostic(Severity.WARNING, __name__, "Package %s not found in ubuntu installed apt sources", package_name)
            return ()

        # Example depends line:
        # Depends: libc6 (>= 2.29), libgcc-s1 (>= 3.4), libstdc++6 (>= 9)
        version: Version | None = None
        packages: dict[tuple[str, Version], list[list[Dependency]]] = {}

        # Process version lines
        for line in contents.split("\n"):
            if line.startswith("Version: "):
                version = UbuntuResolver._parse_version_line(line, package_name)
                if version and (package_name, version) not in packages:
                    packages[(package_name, version)] = []
            elif version is not None and line.startswith("Depends: "):
                UbuntuResolver._parse_dependencies_line(line, package_name, version, packages)
                version = None

        # Sometimes `apt show` will return multiple packages with the same version but different dependencies.
        # For example: `apt show -a dkms`
        # Currently, we do a union over their dependencies
        # TODO: Figure out a better way to handle this # noqa: FIX002, TD002, TD003
        return [
            Package(
                name=pkg_name,
                version=version,
                source=UbuntuResolver(),
                dependencies=set().union(*duplicates),
            )
            for (pkg_name, version), duplicates in packages.items()
        ]

    @staticmethod
    def _parse_version_line(line: str, package_name: str) -> Version | None:
        """Parse version information from apt output line."""
        matched = UbuntuResolver._ubuntu_version.match(line[len("Version: ") :])
        if matched:
            # TODO: Ubuntu versions can include "~", which the semantic_version # noqa: FIX002, TD002, TD003
            #       library does not like. So hack a fix by simply dropping everything after the tilde:
            raw_version = _sanitize_version(matched.group("version").split("~", maxsplit=1)[0])
            return cast("Version", Version.coerce(raw_version))
        diagnostic(Severity.WARNING, __name__, "Failed to parse package %s %s", package_name, line)
        return None

    @staticmethod
    def _parse_dependencies_line(
        line: str, package_name: str, version: Version, packages: dict[tuple[str, Version], list[list[Dependency]]]
    ) -> None:
        """Parse dependencies information from apt output line."""
        deps = []
        for dep in line[9:].split(","):
            for or_segment in dep.split("|"):
                # TODO: For now, treat each ORed dependency as a separate ANDed dependency # noqa: FIX002, TD002, TD003
                matched = UbuntuResolver._pattern.match(or_segment)
                if not matched:
                    error_msg = f"Invalid dependency line in apt output for {package_name}: {line!r}"
                    raise ValueError(error_msg)
                dep_package = matched.group("package")
                dep_version = _clean_dep_version(matched.group("version"))
                try:
                    SimpleSpec(dep_version)
                except ValueError:
                    diagnostic(
                        Severity.WARNING,
                        __name__,
                        "Unparseable dependency version %r for %s, defaulting to *",
                        matched.group("version"),
                        dep_package,
                    )
                    dep_version = "*"

                deps.append((dep_package, dep_version))

        packages[(package_name, version)].append(
            [
                Dependency(
                    package=pkg,
                    semantic_version=SimpleSpec(ver),
                    source=UbuntuResolver(),
                )
                for pkg, ver in deps
            ]
        )

    def resolve(self, dependency: Dependency) -> Iterator[Package]:
        """Resolve a dependency to its packages."""
        if dependency.source != "ubuntu":
            error_msg = f"{self} can not resolve dependencies from other sources ({dependency})"
            raise ValueError(error_msg)

        if dependency.package.startswith("/"):
            # this is a file path, likely produced from native.py
            try:
                deps = [
                    Dependency(package=pkg_name, source=UbuntuResolver.name)
                    for pkg_name in file_to_packages(dependency.package)
                ]
                if deps:
                    yield Package(
                        name=dependency.package,
                        source=dependency.source,
                        version=Version.coerce("0"),
                        dependencies=deps,
                    )
            except (ValueError, subprocess.CalledProcessError):
                diagnostic(
                    Severity.WARNING, __name__, "Failed to resolve native dependencies for %s", dependency.package
                )
        else:
            for package in UbuntuResolver.ubuntu_packages(dependency.package):
                if package.version in dependency.semantic_version:
                    yield package

    def __lt__(self, other: object) -> bool:
        """Make sure that the Ubuntu Classifier runs last."""
        return False

    def is_available(self) -> ResolverAvailability:
        """Check if the resolver is available."""
        try:
            _ = self.tool_path
        except FileNotFoundError:
            return ResolverAvailability(
                is_available=False,
                reason="`Ubuntu` classifier needs to have Docker installed. Try apt install docker.io.",
            )
        return ResolverAvailability(is_available=True)

    def can_resolve_from_source(self, repo: SourceRepository) -> bool:  # noqa: ARG002
        """Check if the resolver can resolve from source."""
        return False

    def resolve_from_source(self, repo: SourceRepository, cache: PackageCache | None = None) -> SourcePackage | None:  # noqa: ARG002
        """Resolve from source repository."""
        return None

    def can_update_dependencies(self, package: Package) -> bool:
        """Check if dependencies can be updated."""
        return package.source != UbuntuResolver.name

    def update_dependencies(self, package: Package) -> Package:
        """Update package dependencies."""
        native_deps = get_native_dependencies(package)
        package.dependencies = package.dependencies.union(frozenset(native_deps))
        return package
