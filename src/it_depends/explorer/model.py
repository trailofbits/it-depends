"""Immutable display models that do not reconstruct executable resolver objects."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True)
class SavedEdge:
    """A saved declaration and the matching components present in the document."""

    name: str
    targets: tuple[str, ...]
    constraint: str = ""
    note: str = ""


@dataclass(frozen=True, kw_only=True)
class SavedNode:
    """One component with an opaque identity and unmodified version text."""

    node_id: str
    name: str
    version: str = ""
    version_range: str = ""
    ecosystem: str = ""
    reference: str = ""
    purl: str = ""
    edges: tuple[SavedEdge, ...] = ()
    vulnerabilities: tuple[str, ...] = ()
    maintenance: tuple[tuple[str, str], ...] = ()
    root: bool = False
    missing: bool = False

    @property
    def group(self) -> str:
        """Return the package grouping label without interpreting its version."""
        return f"{self.ecosystem}:{self.name}" if self.ecosystem else self.name

    @property
    def version_label(self) -> str:
        """Describe the saved version or range for component selection."""
        if self.version:
            return self.version
        if self.version_range:
            return f"Version range: {self.version_range}"
        return "Version not recorded"

    @property
    def label(self) -> str:
        """Return a readable component label."""
        if self.version:
            return f"{self.group}@{self.version}"
        if self.version_range:
            return f"{self.group} ({self.version_label})"
        return self.group


class _Incoming(Mapping[str, tuple[str, ...]]):
    """Resolve a component's parents from lists shared by matching targets."""

    def __init__(self, parents: dict[str, list[tuple[str, ...]]]) -> None:
        self._parents = parents

    def __getitem__(self, node_id: str) -> tuple[str, ...]:
        groups = self._parents[node_id]
        if len(groups) == 1:
            return groups[0]
        return tuple(sorted({parent for group in groups for parent in group}))

    def __iter__(self) -> Iterator[str]:
        return iter(self._parents)

    def __len__(self) -> int:
        return len(self._parents)


@dataclass(frozen=True)
class SavedGraph:
    """A read-only graph with indexed package groups and incoming relationships."""

    kind: str
    nodes: Mapping[str, SavedNode]
    groups: Mapping[str, tuple[str, ...]]
    incoming: Mapping[str, tuple[str, ...]]


def saved_graph(kind: str, nodes: dict[str, SavedNode]) -> SavedGraph:
    """Index the saved relationships, sharing parent lists for reused target tuples."""
    groups: dict[str, list[str]] = defaultdict(list)
    matches: dict[int, tuple[tuple[str, ...], set[str]]] = {}
    for node in nodes.values():
        groups[node.group].append(node.node_id)
        for edge in node.edges:
            if edge.targets:
                _, parents = matches.setdefault(id(edge.targets), (edge.targets, set()))
                parents.add(node.node_id)

    incoming: dict[str, list[tuple[str, ...]]] = defaultdict(list)
    for targets, parents in matches.values():
        shared_parents = tuple(sorted(parents))
        for target in targets:
            incoming[target].append(shared_parents)
    return SavedGraph(
        kind,
        MappingProxyType(nodes),
        MappingProxyType({name: tuple(ids) for name, ids in sorted(groups.items())}),
        _Incoming(dict(incoming)),
    )
