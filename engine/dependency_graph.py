"""
Dependency Graph Engine
=======================
Builds a directed acyclic graph of RCA object dependencies,
then produces a topological load order via Kahn's algorithm.

No static PASS1/PASS2 lists — order is computed from the declared
dependency map in mapping.py.

Usage:
    graph = DependencyGraph(OBJECT_DEPENDENCIES, available_objects)
    order = graph.topological_order()   # list of object names in safe load order
    passes = graph.split_passes()       # {"pass1": [...], "pass2": [...]}
"""
from collections import defaultdict, deque
from typing import Dict, List, Set, Optional
import logging

logger = logging.getLogger(__name__)


class DependencyGraph:
    """
    Directed Acyclic Graph for object insertion ordering.

    Nodes  = RCA object names
    Edges  = "must be loaded before" relationships
    """

    def __init__(self, dependencies: Dict[str, List[str]],
                 available_objects: Optional[Set[str]] = None):
        """
        :param dependencies:     {object: [objects_it_depends_on]}
        :param available_objects: If provided, only include objects in this set.
                                  Objects not available in target org are pruned.
        """
        self.raw_deps      = dependencies
        self.available     = available_objects  # None = all available

        # Build working graph from only available objects
        self.nodes: Set[str]             = set()
        self.edges: Dict[str, List[str]] = defaultdict(list)  # node → dependents
        self.in_degree: Dict[str, int]   = defaultdict(int)

        self._build()

    def _is_available(self, obj: str) -> bool:
        if self.available is None:
            return True
        return obj in self.available

    def _build(self):
        """Build adjacency list and in-degree map from raw dependency declarations."""
        # First pass: collect all available nodes
        for obj, deps in self.raw_deps.items():
            if self._is_available(obj):
                self.nodes.add(obj)

        # Second pass: build edges only between available nodes
        for obj in self.nodes:
            deps = self.raw_deps.get(obj, [])
            self.in_degree[obj] = 0  # ensure entry exists

        for obj in self.nodes:
            deps = self.raw_deps.get(obj, [])
            for dep in deps:
                if dep in self.nodes:
                    # dep → obj  (dep must load before obj)
                    self.edges[dep].append(obj)
                    self.in_degree[obj] += 1
                else:
                    logger.debug(
                        f"  [graph] Dependency {dep} for {obj} not available — skipping edge")

    def topological_order(self) -> List[str]:
        """
        Kahn's algorithm for topological sort.
        Returns objects in safe insertion order.
        Raises ValueError if a cycle is detected (shouldn't happen with Salesforce objects).
        """
        # Copy in-degrees for this run
        in_deg = dict(self.in_degree)

        # Start with all nodes that have no dependencies
        queue = deque(sorted(n for n in self.nodes if in_deg[n] == 0))
        result = []

        while queue:
            node = queue.popleft()
            result.append(node)

            for dependent in sorted(self.edges.get(node, [])):
                in_deg[dependent] -= 1
                if in_deg[dependent] == 0:
                    queue.append(dependent)

        if len(result) != len(self.nodes):
            remaining = self.nodes - set(result)
            raise ValueError(
                f"Dependency cycle detected among: {', '.join(sorted(remaining))}")

        logger.info(f"  [graph] Load order ({len(result)} objects): "
                    f"{' → '.join(result[:5])}{'...' if len(result) > 5 else ''}")
        return result

    def split_passes(self) -> Dict[str, List[str]]:
        """
        Split topological order into logical passes:
          Pass 1: objects with no unsatisfied dependencies (roots + level-1)
          Pass 2: everything else

        "Pass 1" maps to objects where all dependencies are either
        external (Account, Opportunity — never migrated) or have no deps at all.
        """
        order = self.topological_order()

        # Objects that depend on ZERO migrated objects = pass 1
        pass1, pass2 = [], []
        for obj in order:
            deps = self.raw_deps.get(obj, [])
            migrated_deps = [d for d in deps if d in self.nodes]
            if not migrated_deps:
                pass1.append(obj)
            else:
                pass2.append(obj)

        logger.info(f"  [graph] Pass 1 ({len(pass1)}): {pass1}")
        logger.info(f"  [graph] Pass 2 ({len(pass2)}): {pass2}")
        return {"pass1": pass1, "pass2": pass2}

    def ancestors(self, obj: str) -> Set[str]:
        """Return all objects that must be loaded before `obj`."""
        result = set()
        queue = deque(self.raw_deps.get(obj, []))
        while queue:
            dep = queue.popleft()
            if dep not in result and dep in self.nodes:
                result.add(dep)
                queue.extend(self.raw_deps.get(dep, []))
        return result

    def describe(self) -> str:
        """Human-readable description of the graph for logging."""
        lines = ["Dependency Graph:"]
        try:
            order = self.topological_order()
            for obj in order:
                deps = [d for d in self.raw_deps.get(obj, []) if d in self.nodes]
                dep_str = f"← {', '.join(deps)}" if deps else "(no deps)"
                lines.append(f"  {obj:<35} {dep_str}")
        except ValueError as e:
            lines.append(f"  ERROR: {e}")
        return "\n".join(lines)
