"""BrainQuery planner & executor — translates parsed IR into TheBrain API calls.

Uses a name-first resolution strategy with lazy type filtering.
Never traverses down from Type uber-nodes to find matches.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError
from thebrain_mcp.api.errors import TheBrainNotFoundError
from thebrain_mcp.api.models import Link, Thought, ThoughtGraph
from thebrain_mcp.brainquery.ir import (
    MAX_DELETE_BATCH,
    MAX_HOP_DEPTH,
    MAX_SET_BATCH,
    SETTABLE_PROPERTIES,
    BrainQuery,
    ExistenceCondition,
    NodePattern,
    PropertyAssignment,
    RelPattern,
    ReturnField,
    SetClause,
    TypeAssignment,
    WhereAnd,
    WhereClause,
    WhereExpression,
    WhereNot,
    WhereOr,
    WhereXor,
    collect_variables,
)
from thebrain_mcp.brainquery.regex import (
    MAX_SEARCH_TERMS,
    MIN_LITERAL_LENGTH,
    compile_name_regex,
    fullmatch_names,
)
from thebrain_mcp.tools.idempotent import create_thought_once, find_named
from thebrain_mcp.tools.morpher import retype_by_link
from thebrain_mcp.tools.outcome import ACCEPTED_PENDING, CONFIRMED, has_fields, poll

logger = logging.getLogger(__name__)

# Relation type mapping: BrainQuery name -> TheBrain API integer
_RELATION_MAP = {
    "CHILD": 1,
    "PARENT": 2,
    "JUMP": 3,
    "SIBLING": 4,
}

# Relation type -> the ThoughtGraph attribute that lists it
_GRAPH_RELATION_ATTR = {
    "CHILD": "children",
    "PARENT": "parents",
    "JUMP": "jumps",
    "SIBLING": "siblings",
}

# Read against the arrow: a's child is b exactly when b's parent is a.
_REVERSED = {"CHILD": "PARENT", "PARENT": "CHILD", "JUMP": "JUMP", "SIBLING": "SIBLING"}

# Forward wildcard: all types except PARENT (which goes upward)
_FORWARD_TYPES = ["CHILD", "JUMP", "SIBLING"]

# A top-level =~ searches thought names for its literal, then applies the regex.
REGEX_SEARCH_LIMIT = 200

# Paired rows are a product across patterns; past this many they are cut short.
MAX_ROWS = 500

# A query's traversals visit at most this many thoughts in all; past it the
# result is cut short. (The hop limit, MAX_HOP_DEPTH, is checked by the parser.)
MAX_TRAVERSAL_VISITS = 2000

INDEX_WARNING = (
    "=~ found its candidates through TheBrain's name search index, which can be "
    "incomplete on large brains (TheBrainTech/thebrain-api-quickstart-python#1): "
    "an empty or short result does not prove a thought is absent. Match by id, or "
    "traverse from a known thought, to be sure."
)


def _traversal_attrs(rel: RelPattern) -> list[str]:
    """ThoughtGraph attributes a relationship pattern reads, honouring its arrow.

    The wildcard is CHILD|JUMP|SIBLING. A left arrow reads each type reversed
    (CHILD as PARENT and back; JUMP and SIBLING are symmetric); an undirected
    one reads both ways.
    """
    types = rel.rel_types or _FORWARD_TYPES
    if rel.direction == "in":
        types = [_REVERSED[t] for t in types]
    elif rel.direction == "both":
        types = [*types, *(_REVERSED[t] for t in types)]
    return list(dict.fromkeys(_GRAPH_RELATION_ATTR[t] for t in types))


def _dedupe(thoughts: list[Thought]) -> list[Thought]:
    """Thoughts in first-seen order, each once."""
    first: dict[str, Thought] = {}
    for thought in thoughts:
        first.setdefault(thought.id, thought)
    return list(first.values())


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class ResolvedThought:
    """A thought resolved during query execution."""

    id: str
    name: str
    label: str | None = None  # the thought's label (subtitle)
    type_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "label": self.label, "typeId": self.type_id}


@dataclass
class QueryResult:
    """Result of executing a BrainQuery."""

    success: bool
    action: str
    results: dict[str, list[ResolvedThought]] = field(default_factory=dict)
    # One row per matched path, binding each returned variable; None when the
    # MATCH has no relationships to pair.
    rows: list[dict[str, ResolvedThought]] | None = None
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dict."""
        out: dict[str, Any] = {
            "success": self.success,
            "action": self.action,
        }
        if self.results:
            out["results"] = {
                var: [t.to_dict() for t in thoughts]
                for var, thoughts in self.results.items()
            }
        if self.rows is not None:
            out["rows"] = [
                {var: t.to_dict() for var, t in row.items()} for row in self.rows
            ]
        if self.created:
            out["created"] = self.created
        if self.deleted:
            out["deleted"] = self.deleted
        if self.errors:
            out["errors"] = self.errors
        if self.warnings:
            out["warnings"] = self.warnings
        return out


# ---------------------------------------------------------------------------
# Per-execution state
# ---------------------------------------------------------------------------


class _TypeCache:
    """Lazily resolves and caches thought types for a brain."""

    def __init__(self, api: TheBrainAPI, brain_id: str) -> None:
        self._api = api
        self._brain_id = brain_id
        self._types: dict[str, str] | None = None  # name -> type_id

    async def resolve(self, type_name: str) -> str | None:
        """Get the type ID for a type name, fetching types lazily."""
        if self._types is None:
            types = await self._api.get_types(self._brain_id)
            self._types = {}
            for t in types:
                self._types[t.name] = t.id
                if t.label and t.label != t.name:
                    self._types[t.label] = t.id
        return self._types.get(type_name)


@dataclass
class _Context:
    """What one query execution shares: the API, caches, and warnings to report."""

    api: TheBrainAPI
    brain_id: str
    types: _TypeCache
    warnings: list[str] = field(default_factory=list)
    visits: int = 0
    _graphs: dict[tuple[str, bool], ThoughtGraph | None] = field(default_factory=dict)

    @classmethod
    def start(cls, api: TheBrainAPI, brain_id: str) -> _Context:
        return cls(api=api, brain_id=brain_id, types=_TypeCache(api, brain_id))

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def visit(self) -> bool:
        """Count one thought visited by a traversal; False (with a warning) at the cap."""
        if self.visits >= MAX_TRAVERSAL_VISITS:
            self.warn(
                f"The traversal stopped after visiting {MAX_TRAVERSAL_VISITS} thoughts, "
                f"so the result is truncated. Narrow the MATCH: a shorter *N..M, one "
                f"relation type instead of -->, or a starting thought deeper in the tree."
            )
            return False
        self.visits += 1
        return True

    async def graph(self, thought_id: str, *, siblings: bool) -> ThoughtGraph | None:
        """A thought's graph, read once per execution; None when TheBrain refuses it."""
        key = (thought_id, siblings)
        if key not in self._graphs:
            try:
                self._graphs[key] = await self.api.get_thought_graph(
                    self.brain_id, thought_id, include_siblings=siblings
                )
            except TheBrainAPIError:
                self._graphs[key] = None
        return self._graphs[key]


# ---------------------------------------------------------------------------
# Node resolution (name-first strategy)
# ---------------------------------------------------------------------------


async def _resolve_exact(
    api: TheBrainAPI, brain_id: str, name: str
) -> list[Thought]:
    """Resolve thoughts by strict exact name. No search fallback."""
    thought = await api.get_thought_by_name(brain_id, name)
    if thought:
        return [thought]
    return []


async def _resolve_by_id(ctx: _Context, thought_id: str) -> list[Thought]:
    """Resolve the thought with this id; a missing one is an error, not a miss."""
    try:
        return [await ctx.api.get_thought(ctx.brain_id, thought_id)]
    except TheBrainNotFoundError:
        raise ValueError(f"No thought has id '{thought_id}' in this brain.") from None


async def _resolve_by_search(
    api: TheBrainAPI, brain_id: str, query: str, max_results: int = 30,
    *, names_only: bool = True,
) -> list[Thought]:
    """Resolve thoughts via search API (thought names only, unless asked)."""
    try:
        results = await api.search_thoughts(
            brain_id, query, max_results=max_results, only_search_thought_names=names_only
        )
        thoughts = []
        for r in results:
            if r.source_thought:
                thoughts.append(r.source_thought)
        return thoughts
    except TheBrainAPIError:
        return []


async def _resolve_similar(
    api: TheBrainAPI, brain_id: str, name: str
) -> list[Thought]:
    """Resolve thoughts by similarity (SIMILAR): exact name first, then search fallback.

    The fallback searches note content as well as names, as it always has.
    Results are ranked by similarity — shorter, closer matches first.
    """
    # Step 1: exact name lookup (cheap)
    thought = await api.get_thought_by_name(brain_id, name)
    if thought:
        return [thought]

    # Step 2: search fallback
    candidates = await _resolve_by_search(api, brain_id, name, max_results=10, names_only=False)

    # Rank by similarity: prefer shorter names and those containing the query
    name_lower = name.lower()

    def _similarity_key(t: Thought) -> tuple[int, int, str]:
        t_lower = t.name.lower()
        # Exact match first (distance 0), then by edit distance proxy
        if t_lower == name_lower:
            return (0, 0, t_lower)
        # Starts-with gets priority
        starts = 0 if t_lower.startswith(name_lower) else 1
        return (1, starts, t_lower)

    candidates.sort(key=_similarity_key)
    return candidates


def _regex_search_terms(clause: WhereClause) -> tuple[str, ...]:
    """The words a top-level =~ searches for; a pattern with none is a full scan, refused."""
    terms = compile_name_regex(clause.value).search_terms
    if not terms:
        raise ValueError(_full_scan_message(clause))
    return terms


def _full_scan_message(clause: WhereClause) -> str:
    var, pattern = clause.variable, clause.value
    anchor = "p" if var != "p" else "q"
    scoped = f"-[:CHILD*1..3]->({var}) WHERE {var}.name =~ \"{pattern}\" RETURN {var}"
    return (
        f"=~ \"{pattern}\" would scan every thought in the brain, and TheBrain cannot "
        f"do that: its name search finds whole words and word beginnings, so a pattern "
        f"needs a literal word of at least {MIN_LITERAL_LENGTH} characters at a word start "
        f"(first, or after .*, \\b, \\s, a space or ^) in every alternative, and at most "
        f"{MAX_SEARCH_TERMS} words to search for. This one has none. Scope it instead:\n"
        f"  - start from a known thought and traverse (up to {MAX_HOP_DEPTH} hops): "
        f"MATCH ({anchor} {{name: \"…\"}}){scoped}\n"
        f"  - or start from its id: MATCH ({anchor} {{id: \"…\"}}){scoped}\n"
        f"  - or add a literal word that starts the name or follows .* or a space, "
        f"such as \".*Walsh.*\"."
    )


async def _resolve_regex(ctx: _Context, clause: WhereClause) -> list[Thought]:
    """Resolve a top-level =~: search names for its words, then apply the regex."""
    candidates: list[Thought] = []
    for term in _regex_search_terms(clause):
        found = await _resolve_by_search(
            ctx.api, ctx.brain_id, term, max_results=REGEX_SEARCH_LIMIT
        )
        if len(found) >= REGEX_SEARCH_LIMIT:
            ctx.warn(
                f"The name search for \"{term}\" hit its {REGEX_SEARCH_LIMIT}-result "
                f"limit, so some matches may be missing. Put a longer literal in "
                f"the pattern."
            )
        candidates.extend(found)
    ctx.warn(INDEX_WARNING)
    return await _filter_clause(_dedupe(candidates), clause)


async def _filter_by_type(
    ctx: _Context,
    candidates: list[Thought],
    type_name: str,
) -> list[Thought]:
    """Filter candidates by type, fetching full thought details if needed."""
    type_id = await ctx.types.resolve(type_name)
    if type_id is None:
        return []  # Unknown type

    filtered = []
    for candidate in candidates:
        # If the candidate already has type_id populated, check it directly
        if candidate.type_id is not None:
            if candidate.type_id == type_id:
                filtered.append(candidate)
            continue

        # Otherwise fetch full thought to check type
        try:
            full = await ctx.api.get_thought(ctx.brain_id, candidate.id)
            if full.type_id == type_id:
                filtered.append(full)
        except TheBrainAPIError:
            continue

    return filtered

# ---------------------------------------------------------------------------
# Compound WHERE helpers
# ---------------------------------------------------------------------------


def _validate_where_expr(expr: WhereExpression | None) -> None:
    """Validate a WHERE expression tree.

    Raises ValueError for:
    - Cross-variable OR or XOR
    - NOT as the sole constraint on an unconstrained node (no chain context)
    """
    if expr is None:
        return
    if isinstance(expr, (WhereClause, ExistenceCondition)):
        return
    if isinstance(expr, WhereNot):
        _validate_where_expr(expr.operand)
        return
    if isinstance(expr, WhereAnd):
        for op in expr.operands:
            _validate_where_expr(op)
        return
    if isinstance(expr, (WhereOr, WhereXor)):
        variables = collect_variables(expr)
        kind = "OR" if isinstance(expr, WhereOr) else "XOR"
        if len(variables) > 1:
            raise ValueError(
                f"{kind} across different variables ({', '.join(sorted(variables))}) "
                f"is not supported. Use separate queries instead."
            )
        for op in expr.operands:
            _validate_where_expr(op)


def _where_for_variables(
    expr: WhereExpression | None,
) -> dict[str, WhereExpression]:
    """Decompose a WHERE expression into per-variable subtrees.

    Top-level AND is split by variable. OR/XOR is kept as a unit (single-variable only).
    NOT is kept with its operand's variable.
    """
    if expr is None:
        return {}
    if isinstance(expr, WhereClause):
        return {expr.variable: expr}
    if isinstance(expr, ExistenceCondition):
        return {expr.variable: expr}
    if isinstance(expr, WhereNot):
        variables = collect_variables(expr)
        if len(variables) == 1:
            var = next(iter(variables))
            return {var: expr}
        return {}
    if isinstance(expr, (WhereOr, WhereXor)):
        # Single-variable OR/XOR (validated earlier)
        variables = collect_variables(expr)
        if len(variables) == 1:
            var = next(iter(variables))
            return {var: expr}
        return {}
    if isinstance(expr, WhereAnd):
        result: dict[str, list[WhereExpression]] = {}
        for op in expr.operands:
            op_vars = collect_variables(op)
            if len(op_vars) == 1:
                var = next(iter(op_vars))
                result.setdefault(var, []).append(op)
            else:
                # Multi-variable operand within AND — distribute to each var
                for var in op_vars:
                    result.setdefault(var, []).append(op)
        return {
            var: ops[0] if len(ops) == 1 else WhereAnd(operands=ops)
            for var, ops in result.items()
        }
    return {}



def _get_property(thought: Thought, prop: str) -> Any:
    """Get a property value from a Thought by canonical property name."""
    accessors: dict[str, Any] = {
        "name": lambda t: t.name,
        "id": lambda t: t.id,
        "label": lambda t: t.label,
        "typeId": lambda t: t.type_id,
        "foregroundColor": lambda t: t.foreground_color,
        "backgroundColor": lambda t: t.background_color,
        "kind": lambda t: t.kind,
    }
    accessor = accessors.get(prop)
    return accessor(thought) if accessor else None


def _check_existence(thought: Thought, cond: ExistenceCondition) -> bool:
    """Check if a thought satisfies an existence condition."""
    value = _get_property(thought, cond.property)
    is_null = value is None
    if cond.negated:  # IS NOT NULL
        return not is_null
    return is_null  # IS NULL




# Case-insensitive name tests; SIMILAR, used as a filter, is a substring test.
_NAME_TESTS: dict[str, Callable[[str, str], bool]] = {
    "CONTAINS": lambda name, val: val.lower() in name.lower(),
    "STARTS WITH": lambda name, val: name.lower().startswith(val.lower()),
    "ENDS WITH": lambda name, val: name.lower().endswith(val.lower()),
    "SIMILAR": lambda name, val: val.lower() in name.lower(),
}


async def _filter_clause(candidates: list[Thought], clause: WhereClause) -> list[Thought]:
    """The candidates a single WHERE clause keeps — the one matcher for every clause."""
    if clause.field == "id":
        wanted = clause.value.lower()
        return [t for t in candidates if t.id.lower() == wanted]
    if clause.operator == "=":
        return [t for t in candidates if t.name == clause.value]
    if clause.operator == "=~":
        verdicts = await fullmatch_names(
            compile_name_regex(clause.value), [t.name for t in candidates]
        )
        return [t for t, keep in zip(candidates, verdicts, strict=True) if keep]
    test = _NAME_TESTS[clause.operator]
    return [t for t in candidates if test(t.name, clause.value)]


async def _apply_filter(candidates: list[Thought], expr: WhereExpression) -> list[Thought]:
    """In-memory filtering of candidates against a compound WHERE expression."""
    if isinstance(expr, ExistenceCondition):
        return [t for t in candidates if _check_existence(t, expr)]
    if isinstance(expr, WhereClause):
        return await _filter_clause(candidates, expr)
    if isinstance(expr, WhereNot):
        excluded = await _apply_filter(candidates, expr.operand)
        excluded_ids = {t.id for t in excluded}
        return [t for t in candidates if t.id not in excluded_ids]
    if isinstance(expr, WhereAnd):
        result = candidates
        for op in expr.operands:
            result = await _apply_filter(result, op)
        return result
    if isinstance(expr, WhereXor):
        # Symmetric difference: in exactly one branch but not both
        branch_sets: list[set[str]] = []
        branch_thoughts: dict[str, Thought] = {}
        for op in expr.operands:
            matched = await _apply_filter(candidates, op)
            branch_sets.append({t.id for t in matched})
            for t in matched:
                branch_thoughts[t.id] = t
        # XOR: present in exactly one branch
        all_ids = set.union(*branch_sets) if branch_sets else set()
        xor_ids: set[str] = set()
        for tid in all_ids:
            count = sum(1 for bs in branch_sets if tid in bs)
            if count == 1:
                xor_ids.add(tid)
        return [branch_thoughts[tid] for tid in xor_ids if tid in branch_thoughts]
    if isinstance(expr, WhereOr):
        seen: set[str] = set()
        result: list[Thought] = []
        for op in expr.operands:
            for t in await _apply_filter(candidates, op):
                if t.id not in seen:
                    result.append(t)
                    seen.add(t.id)
        return result
    return candidates


async def _resolve_single_clause(ctx: _Context, clause: WhereClause) -> list[Thought]:
    """Resolve a single WHERE clause to thoughts via the API."""
    if clause.field == "id":
        return await _resolve_by_id(ctx, clause.value)
    op = clause.operator
    if op == "=":
        return await _resolve_exact(ctx.api, ctx.brain_id, clause.value)
    if op == "SIMILAR":
        return await _resolve_similar(ctx.api, ctx.brain_id, clause.value)
    if op == "=~":
        return await _resolve_regex(ctx, clause)
    candidates = await _resolve_by_search(ctx.api, ctx.brain_id, clause.value)
    return await _filter_clause(candidates, clause)



def _has_positive_clause(expr: WhereExpression) -> bool:
    """Check whether an expression contains at least one positive (non-NOT) search-driving clause.

    ExistenceCondition is a filter (can't drive a search), so it returns False.
    """
    if isinstance(expr, WhereClause):
        return True
    if isinstance(expr, ExistenceCondition):
        return False  # filter only, can't drive a search
    if isinstance(expr, WhereNot):
        return False
    if isinstance(expr, (WhereAnd, WhereOr, WhereXor)):
        return any(_has_positive_clause(op) for op in expr.operands)
    return False



async def _evaluate_where(ctx: _Context, expr: WhereExpression) -> list[Thought]:
    """Recursively evaluate a compound WHERE expression against the API."""
    if isinstance(expr, WhereClause):
        return await _resolve_single_clause(ctx, expr)
    if isinstance(expr, ExistenceCondition):
        # Existence checks can't drive a search on their own — they need
        # a candidate set from a chain traversal or a sibling positive clause.
        raise ValueError(
            "IS NULL / IS NOT NULL cannot be used as the sole constraint. "
            "Combine with a name condition (AND) or use on a traversal target."
        )
    if isinstance(expr, WhereNot):
        # NOT cannot drive a search on its own — it needs a candidate set
        # provided by a chain traversal or a sibling positive constraint.
        # If we reach here, it means NOT is the sole constraint for direct
        # resolution — reject it.
        raise ValueError(
            "NOT requires at least one positive constraint to filter against. "
            "Use AND with a positive condition, or place NOT on a traversal target."
        )
    if isinstance(expr, WhereOr):
        seen: set[str] = set()
        result: list[Thought] = []
        for op in expr.operands:
            for t in await _evaluate_where(ctx, op):
                if t.id not in seen:
                    result.append(t)
                    seen.add(t.id)
        return result
    if isinstance(expr, WhereXor):
        # Symmetric difference via API: evaluate each branch independently
        branch_sets: list[set[str]] = []
        branch_thoughts: dict[str, Thought] = {}
        for op in expr.operands:
            matched = await _evaluate_where(ctx, op)
            branch_sets.append({t.id for t in matched})
            for t in matched:
                branch_thoughts[t.id] = t
        all_ids = set.union(*branch_sets) if branch_sets else set()
        xor_ids: set[str] = set()
        for tid in all_ids:
            count = sum(1 for bs in branch_sets if tid in bs)
            if count == 1:
                xor_ids.add(tid)
        return [branch_thoughts[tid] for tid in xor_ids if tid in branch_thoughts]
    if isinstance(expr, WhereAnd):
        # Separate positive operands (that can drive search) from NOT operands
        positive_ops = [op for op in expr.operands if _has_positive_clause(op)]
        not_ops = [op for op in expr.operands if not _has_positive_clause(op)]

        if not positive_ops:
            raise ValueError(
                "NOT requires at least one positive constraint to filter against. "
                "Add a positive condition with AND."
            )

        # Evaluate positive operands and intersect
        sets: list[list[Thought]] = []
        for op in positive_ops:
            sets.append(await _evaluate_where(ctx, op))
        if not sets:
            return []
        common_ids = set.intersection(*(set(t.id for t in s) for s in sets))
        candidates = [t for t in sets[0] if t.id in common_ids]

        # Apply NOT operands as post-filters
        for not_op in not_ops:
            candidates = await _apply_filter(candidates, not_op)

        return candidates
    return []


def _regex_lookups(expr: WhereExpression) -> list[WhereClause]:
    """The =~ clauses of *expr* that look thoughts up, which a NOT only filters."""
    if isinstance(expr, WhereClause):
        return [expr] if expr.operator == "=~" and expr.field == "name" else []
    if isinstance(expr, (WhereAnd, WhereOr, WhereXor)):
        return [c for operand in expr.operands for c in _regex_lookups(operand)]
    return []


def _anchored(node: NodePattern, var_where: WhereExpression | None) -> bool:
    """Whether a node is found by its id or name, so its WHERE only confirms it.

    An {id} always anchors. A {name} anchors beside a =~, which would otherwise
    ignore it and search for the pattern; beside any other WHERE the WHERE drives
    and the name is ignored (an old quirk, kept).
    """
    if node.properties.get("id"):
        return True
    return bool(node.properties.get("name")) and (
        var_where is None or bool(_regex_lookups(var_where))
    )


async def _resolve_node(
    ctx: _Context,
    node: NodePattern,
    var_where: WhereExpression | None,
) -> list[Thought]:
    """Resolve a node pattern to concrete thoughts.

    Dispatch by operator:
    - {id: "…"} or WHERE n.id = → get_thought by id (missing id is an error)
    - {name: "value"} or WHERE = → strict exact match (no fallback); beside a
      WHERE =~ the name finds the thought and the regex confirms it
    - WHERE CONTAINS  → name search + substring filter
    - WHERE STARTS WITH → name search + prefix filter
    - WHERE ENDS WITH → name search + suffix filter
    - WHERE =~ → name search for the regex's literal + full-match filter
    - WHERE SIMILAR → similarity (exact → search → rank)
    - Type label only → resolve the type thought itself
    """
    by_id = node.properties.get("id")
    name_exact = node.properties.get("name")
    candidates: list[Thought] = []

    if _anchored(node, var_where):
        # An id or a name names the thought; the WHERE then only confirms it.
        if by_id:
            candidates = await _resolve_by_id(ctx, by_id)
            if name_exact:
                candidates = [t for t in candidates if t.name == name_exact]
        else:
            candidates = await _resolve_exact(ctx.api, ctx.brain_id, name_exact)
        if var_where:
            candidates = await _apply_filter(candidates, var_where)
    elif var_where:
        candidates = await _evaluate_where(ctx, var_where)
    elif name_exact:
        # Inline property {name: "value"} → strict exact match
        candidates = await _resolve_exact(ctx.api, ctx.brain_id, name_exact)
    elif node.label:
        # Type-only query: return the type thought itself as anchor
        type_id = await ctx.types.resolve(node.label)
        if type_id:
            try:
                type_thought = await ctx.api.get_thought(ctx.brain_id, type_id)
                return [type_thought]
            except TheBrainAPIError:
                pass
        return []

    if not candidates:
        return []

    # Lazy type filtering (only if candidates AND type label)
    if node.label and candidates:
        candidates = await _filter_by_type(ctx, candidates, node.label)

    return candidates


# ---------------------------------------------------------------------------
# Relationship traversal
# ---------------------------------------------------------------------------


async def _neighbours(ctx: _Context, thought_id: str, attrs: list[str]) -> list[Thought]:
    """Thoughts related to *thought_id* through any of the graph *attrs*."""
    graph = await ctx.graph(thought_id, siblings="siblings" in attrs)
    if graph is None:
        return []
    return _dedupe([t for attr in attrs for t in getattr(graph, attr, None) or []])


async def _reach(
    ctx: _Context, source: Thought, rel: RelPattern, path: set[str]
) -> list[Thought]:
    """Thoughts *rel* reaches from *source*, breadth first, never revisiting *path*.

    Reports thoughts first reached between rel.min_hops and rel.max_hops away;
    a single hop is min = max = 1. *path* holds the thoughts already bound on
    this row, so a pattern never returns to its own start.
    """
    attrs = _traversal_attrs(rel)
    visited = {source.id, *path}
    frontier = [source]
    reached: list[Thought] = []
    for depth in range(1, rel.max_hops + 1):
        next_frontier: list[Thought] = []
        for thought in frontier:
            for t in await _neighbours(ctx, thought.id, attrs):
                if t.id in visited:
                    continue
                if not ctx.visit():
                    return reached
                visited.add(t.id)
                next_frontier.append(t)
                if depth >= rel.min_hops:
                    reached.append(t)
        frontier = next_frontier
        if not frontier:
            break
    return reached


async def _connected(ctx: _Context, source: Thought, rel: RelPattern, target: Thought) -> bool:
    """Whether *rel* leads from *source* to an already bound *target*."""
    return any(t.id == target.id for t in await _reach(ctx, source, rel, set()))


# ---------------------------------------------------------------------------
# Format results for output
# ---------------------------------------------------------------------------


def _thought_to_resolved(thought: Thought) -> ResolvedThought:
    return ResolvedThought(
        id=thought.id,
        name=thought.name,
        label=thought.label,
        type_id=thought.type_id,
    )


def _format_return(
    return_fields: list[ReturnField],
    resolved: dict[str, list[ResolvedThought]],
) -> dict[str, list[ResolvedThought]]:
    """Filter resolved results to only include requested return variables."""
    if not return_fields:
        return resolved

    requested_vars = {rf.variable for rf in return_fields}
    return {var: thoughts for var, thoughts in resolved.items() if var in requested_vars}


def _format_rows(
    return_fields: list[ReturnField], rows: list[dict[str, Thought]]
) -> list[dict[str, ResolvedThought]]:
    """Rows narrowed to the returned variables, each distinct row once."""
    requested = {rf.variable for rf in return_fields}
    formatted: dict[tuple[tuple[str, str], ...], dict[str, ResolvedThought]] = {}
    for row in rows:
        kept = {var: t for var, t in row.items() if not requested or var in requested}
        key = tuple(sorted((var, t.id) for var, t in kept.items()))
        formatted.setdefault(key, {var: _thought_to_resolved(t) for var, t in kept.items()})
    return list(formatted.values())


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


async def execute(
    api: TheBrainAPI,
    brain_id: str,
    query: BrainQuery,
) -> QueryResult:
    """Execute a parsed BrainQuery against TheBrain API.

    Args:
        api: TheBrain API client
        brain_id: The brain to query
        query: Parsed BrainQuery IR

    Returns:
        QueryResult with matched/created entities
    """
    ctx = _Context.start(api, brain_id)
    resolved: dict[str, list[Thought]] = {}
    rows: list[dict[str, Thought]] | None = None
    result = QueryResult(success=True, action=query.action)

    try:
        if query.action == "match":
            rows = await _execute_match(ctx, query, resolved)
            if query.set_clause:
                await _execute_set(
                    api, brain_id, query.set_clause, ctx.types, resolved, result
                )
        elif query.action == "create":
            await _execute_create(api, brain_id, query, ctx.types, resolved, result)
        elif query.action == "match_create":
            rows = await _execute_match(ctx, query, resolved)
            await _execute_create(api, brain_id, query, ctx.types, resolved, result)
        elif query.action in ("merge", "match_merge"):
            rows = await _execute_merge(ctx, query, resolved, result)
        elif query.action == "match_delete":
            rows = await _execute_match(ctx, query, resolved)
            await _execute_delete(api, brain_id, query, ctx.types, resolved, result)
    except Exception as e:
        result.success = False
        result.errors.append(str(e))
        result.warnings = ctx.warnings
        return result

    # Convert Thought objects to ResolvedThought for output
    resolved_output = {
        var: [_thought_to_resolved(t) for t in thoughts]
        for var, thoughts in resolved.items()
    }

    result.results = _format_return(query.return_fields, resolved_output)
    if rows is not None:
        result.rows = _format_rows(query.return_fields, rows)
    result.warnings = ctx.warnings
    return result


def _components(variables: list[str], rels: list[RelPattern]) -> list[list[str]]:
    """Group pattern variables into connected patterns, in first-seen order."""
    group = {var: {var} for var in variables}
    for rel in rels:
        merged = group[rel.source] | group[rel.target]
        for var in merged:
            group[var] = merged
    seen: list[set[str]] = []
    for var in variables:
        if group[var] not in seen:
            seen.append(group[var])
    return [[var for var in variables if var in members] for members in seen]


def _product(ctx: _Context, parts: list[list[dict[str, Thought]]]) -> list[dict[str, Thought]]:
    """Every combination of one row from each part, cut at MAX_ROWS."""
    rows: list[dict[str, Thought]] = []
    for combo in itertools.product(*parts):
        if len(rows) == MAX_ROWS:
            ctx.warn(f"Only the first {MAX_ROWS} rows are returned; narrow the MATCH.")
            break
        rows.append({var: t for row in combo for var, t in row.items()})
    return rows


async def _execute_match(
    ctx: _Context,
    query: BrainQuery,
    resolved: dict[str, list[Thought]],
) -> list[dict[str, Thought]] | None:
    """Execute the MATCH portion of a query.

    Fills *resolved* with each variable's thoughts and returns one row per
    matched path (None when the MATCH has no relationships). A variable's list
    keeps the thoughts found where it is bound; the rows pair them up.
    """
    # Validate compound WHERE up front
    _validate_where_expr(query.where_expr)

    # Decompose WHERE into per-variable subtrees
    var_wheres = _where_for_variables(query.where_expr)

    # Only MATCH relationships are read here; CREATE and MERGE ones are written later.
    rels = [r for r in query.relationships if r.phase == "match"]
    match_nodes = [
        n for n in query.nodes
        if query.action not in ("match_create", "match_merge")
        or n.variable in query.match_variables
    ]

    # Determine which target vars can be resolved via traversal vs need direct resolution.
    # A target var needs direct resolution if it has its own name/id/label/where constraints.
    target_vars = {r.target for r in rels}
    has_own_criteria = set()
    for node in match_nodes:
        if node.properties:
            has_own_criteria.add(node.variable)
        elif node.label and node.variable not in target_vars:
            # A type label on a source node triggers direct resolution,
            # but on a target node it's applied as a post-traversal filter.
            has_own_criteria.add(node.variable)
    # WHERE on non-target variables triggers direct resolution;
    # WHERE on target variables is applied as post-filter after traversal.
    for var in var_wheres:
        if var not in target_vars:
            has_own_criteria.add(var)

    # Traversal targets whose WHERE is purely negative (bare NOT) should NOT
    # force direct resolution — the chain provides the candidate set and NOT
    # is applied as a post-filter. Remove them from has_own_criteria so they
    # go through the traversal path instead.
    for var in list(has_own_criteria & target_vars):
        var_where = var_wheres.get(var)
        if var_where and not _has_positive_clause(var_where):
            node = next((n for n in match_nodes if n.variable == var), None)
            if node and not node.properties:
                has_own_criteria.discard(var)

    # Targets that have their own criteria get resolved directly, then kept only
    # where a relationship reaches them.
    # The rest are found by name search, so refuse a =~ that would scan every
    # thought before making any API call.
    lookups = [n for n in match_nodes if n.variable not in target_vars - has_own_criteria]
    for node in lookups:
        var_where = var_wheres.get(node.variable)
        if var_where and not _anchored(node, var_where):
            for clause in _regex_lookups(var_where):
                _regex_search_terms(clause)

    direct: dict[str, list[Thought]] = {}
    for node in lookups:
        direct[node.variable] = await _resolve_node(ctx, node, var_wheres.get(node.variable))
        resolved[node.variable] = direct[node.variable]

    if not rels:
        return None

    nodes = {n.variable: n for n in match_nodes}
    parts = []
    for variables in _components([n.variable for n in match_nodes], rels):
        part_rels = [r for r in rels if r.source in variables]
        parts.append(
            await _match_pattern(ctx, variables, part_rels, nodes, direct, var_wheres, resolved)
        )
    return _product(ctx, parts)


async def _match_pattern(
    ctx: _Context,
    variables: list[str],
    rels: list[RelPattern],
    nodes: dict[str, NodePattern],
    direct: dict[str, list[Thought]],
    var_wheres: dict[str, WhereExpression],
    resolved: dict[str, list[Thought]],
) -> list[dict[str, Thought]]:
    """Rows for one connected pattern, binding its traversal targets into *resolved*."""
    rows: list[dict[str, Thought]] = [{}]
    bound: set[str] = set()

    def bind(var: str) -> None:
        nonlocal rows
        rows = [{**row, var: t} for row in rows for t in direct.get(var, [])]
        bound.add(var)

    pending = list(rels)
    while pending:
        # Walk from what is bound; else start where a thought was resolved directly.
        rel = next((r for r in pending if r.source in bound), None) or next(
            (r for r in pending if r.source in direct), pending[0]
        )
        pending.remove(rel)
        if rel.source not in bound:
            bind(rel.source)

        if rel.target in bound:
            # The pattern closes a cycle onto a variable it already bound.
            rows = [row for row in rows
                    if await _connected(ctx, row[rel.source], rel, row[rel.target])]
            continue

        reached = [
            (row, await _reach(ctx, row[rel.source], rel, {t.id for t in row.values()}))
            for row in rows
        ]
        kept = await _filter_target(
            ctx, _dedupe([t for _, found in reached for t in found]),
            nodes.get(rel.target), var_wheres.get(rel.target),
        )
        if rel.target in direct:
            direct_ids = {t.id for t in direct[rel.target]}
            kept = [t for t in kept if t.id in direct_ids]
        kept_ids = {t.id for t in kept}
        rows = [{**row, rel.target: t} for row, found in reached for t in found
                if t.id in kept_ids]
        resolved[rel.target] = kept
        bound.add(rel.target)

    for var in variables:
        if var not in bound:
            bind(var)
    return rows


async def _filter_target(
    ctx: _Context,
    traversed: list[Thought],
    target_node: NodePattern | None,
    target_where: WhereExpression | None,
) -> list[Thought]:
    """Apply a traversal target's type label and WHERE.

    A target with a name or id property was resolved directly, and is kept
    where the traversal reaches it (see _execute_match).
    """
    if target_node and target_node.label and traversed:
        traversed = await _filter_by_type(ctx, traversed, target_node.label)
    if target_where and traversed:
        traversed = await _apply_filter(traversed, target_where)
    return traversed


async def _execute_create(
    api: TheBrainAPI,
    brain_id: str,
    query: BrainQuery,
    type_cache: _TypeCache,
    resolved: dict[str, list[Thought]],
    result: QueryResult,
) -> None:
    """Execute the CREATE portion of a query."""
    for rel in query.relationships:
        if rel.phase != "create":
            continue  # MATCH relationships were read, not written
        source_thoughts = resolved.get(rel.source, [])
        target_node = next(
            (n for n in query.nodes if n.variable == rel.target), None
        )

        if not target_node:
            result.errors.append(f"No node pattern for variable '{rel.target}'.")
            result.success = False
            continue

        # Case 1: Both source and target already resolved — create link only
        target_thoughts = resolved.get(rel.target, [])
        if source_thoughts and target_thoughts:
            for src in source_thoughts:
                for tgt in target_thoughts:
                    relation = _RELATION_MAP.get(rel.rel_types[0], 1)
                    link_data = {
                        "thoughtIdA": src.id,
                        "thoughtIdB": tgt.id,
                        "relation": relation,
                    }
                    link_result = await api.create_link(brain_id, link_data)
                    result.created.append({
                        "type": "link",
                        "linkId": link_result.get("id"),
                        "from": src.name,
                        "to": tgt.name,
                        "relation": rel.rel_types[0],
                    })
            continue

        # Case 2: Source resolved, target needs creation
        if source_thoughts and not target_thoughts:
            name = target_node.properties.get("name")
            if not name:
                result.errors.append(
                    f"Cannot create thought for '{rel.target}': no name specified."
                )
                result.success = False
                continue

            # Resolve type if specified
            type_id = None
            if target_node.label:
                type_id = await type_cache.resolve(target_node.label)

            for src in source_thoughts:
                relation = _RELATION_MAP.get(rel.rel_types[0], 1)
                thought_data: dict[str, Any] = {
                    "name": name,
                    "kind": 1,
                    "acType": 0,
                    "sourceThoughtId": src.id,
                    "relation": relation,
                }
                if type_id:
                    thought_data["typeId"] = type_id

                created = await create_thought_once(api, brain_id, thought_data)
                thought_id = created.get("id")
                result.created.append({
                    "type": "thought",
                    "thoughtId": thought_id,
                    "name": name,
                    "parent": src.name,
                    "relation": rel.rel_types[0],
                    "typeId": type_id,
                })

                # Add to resolved so subsequent operations can reference it
                if thought_id:
                    new_thought = Thought.model_validate({
                        "id": thought_id,
                        "brainId": brain_id,
                        "name": name,
                        "kind": 1,
                        "acType": 0,
                        "typeId": type_id,
                    })
                    resolved.setdefault(rel.target, []).append(new_thought)
            continue

        # Case 3: No source resolved
        if not source_thoughts:
            result.errors.append(
                f"Could not resolve source '{rel.source}' — "
                f"try providing a thought ID or navigating from a known type."
            )
            result.success = False

    # Handle standalone creates (no relationship)
    if not query.relationships:
        for node in query.nodes:
            if node.variable in resolved:
                continue

            name = node.properties.get("name")
            if not name:
                result.errors.append(
                    f"Cannot create thought for '{node.variable}': no name specified."
                )
                result.success = False
                continue

            type_id = None
            if node.label:
                type_id = await type_cache.resolve(node.label)

            thought_data = {
                "name": name,
                "kind": 1,
                "acType": 0,
            }
            if type_id:
                thought_data["typeId"] = type_id

            created = await create_thought_once(api, brain_id, thought_data)
            thought_id = created.get("id")
            result.created.append({
                "type": "thought",
                "thoughtId": thought_id,
                "name": name,
                "typeId": type_id,
            })


async def _execute_set(
    api: TheBrainAPI,
    brain_id: str,
    set_clause: SetClause,
    type_cache: _TypeCache,
    resolved: dict[str, list[Thought]],
    result: QueryResult,
) -> None:
    """Execute the SET portion of a query — update matched thoughts."""
    result.action = "match_set"

    # Group assignments by variable
    var_assignments: dict[str, list[PropertyAssignment | TypeAssignment]] = {}
    for assignment in set_clause.assignments:
        var_assignments.setdefault(assignment.variable, []).append(assignment)

    for var, assignments in var_assignments.items():
        thoughts = resolved.get(var, [])
        if not thoughts:
            continue

        # Safety: bulk modification limit
        if len(thoughts) > MAX_SET_BATCH:
            raise ValueError(
                f"SET would affect {len(thoughts)} thoughts (max {MAX_SET_BATCH}). "
                f"Narrow the MATCH to reduce the target set."
            )

        for thought in thoughts:
            updates: dict[str, Any] = {}

            for assignment in assignments:
                if isinstance(assignment, PropertyAssignment):
                    api_field = SETTABLE_PROPERTIES.get(assignment.property)
                    if api_field:
                        updates[api_field] = assignment.value
                elif isinstance(assignment, TypeAssignment):
                    type_id = await type_cache.resolve(assignment.type_name)
                    if type_id is None:
                        raise ValueError(
                            f"Unknown type '{assignment.type_name}'. "
                            f"Check available types with get_types."
                        )
                    updates["typeId"] = type_id

            if updates:
                await api.update_thought(brain_id, thought.id, updates)

                # TheBrain answers 200 to a PATCH it only partly applies (v1
                # ignores unpatchable paths and can silently refuse a retype,
                # issue #187), so read the thought back by id.
                read_back, confirmed = await poll(
                    api,
                    lambda: api.get_thought(brain_id, thought.id),
                    lambda t: has_fields(t, updates),
                )
                entry: dict[str, Any] = {
                    "type": "update",
                    "thoughtId": thought.id,
                    "status": CONFIRMED if confirmed else ACCEPTED_PENDING,
                }
                if "typeId" in updates:
                    persisted = read_back is not None and read_back.type_id == updates["typeId"]
                    if not persisted and (retyped := await retype_by_link(
                        api, brain_id, thought.id, updates["typeId"]
                    )):
                        persisted = True
                        entry["typeChangeVia"] = "type_link"
                        if has_fields(retyped, updates):
                            entry["status"] = CONFIRMED
                    entry["typeChangePersisted"] = persisted
                    if not persisted:
                        result.errors.append(
                            f"Type change for thought {thought.id} did not persist: TheBrain "
                            f"accepted the request to set type {updates['typeId']!r} but "
                            "did not apply it, nor did a type link set it."
                        )
                        updates = {k: v for k, v in updates.items() if k != "typeId"}

                # Update in-memory thought to reflect changes
                if "name" in updates and updates["name"] is not None:
                    thought.name = updates["name"]
                if "label" in updates:
                    thought.label = updates["label"]
                if "foregroundColor" in updates:
                    thought.foreground_color = updates["foregroundColor"]
                if "backgroundColor" in updates:
                    thought.background_color = updates["backgroundColor"]
                if "typeId" in updates:
                    thought.type_id = updates["typeId"]

                result.created.append({**entry, "name": thought.name, "updates": updates})


# The relation read from the other end: A is B's child exactly when B is A's parent.
_INVERSE_RELATION = {1: 2, 2: 1, 3: 3, 4: 4}


def _links_as(link: Link, source_id: str, relation: int) -> bool:
    """Whether *link* relates its *source_id* end to the other as *relation*."""
    if link.thought_id_a == source_id:
        return link.relation == relation
    return link.relation == _INVERSE_RELATION.get(relation)


def _merge_anchor(
    query: BrainQuery, variable: str, resolved: dict[str, list[Thought]]
) -> tuple[str | None, int]:
    """A resolved thought the MERGE pattern links *variable* to, and how *variable* relates to it."""
    for rel in query.relationships:
        if rel.phase != "merge":
            continue
        relation = _RELATION_MAP.get(rel.rel_types[0], 1)
        if rel.target == variable and resolved.get(rel.source):
            return resolved[rel.source][0].id, relation
        if rel.source == variable and resolved.get(rel.target):
            return resolved[rel.target][0].id, _INVERSE_RELATION[relation]
    return None, 1


async def _execute_merge(
    ctx: _Context,
    query: BrainQuery,
    resolved: dict[str, list[Thought]],
    result: QueryResult,
) -> list[dict[str, Thought]] | None:
    """Execute MERGE — match or create with idempotent semantics.

    Returns the MATCH phase's rows for a match_merge (None otherwise).
    """
    api, brain_id, type_cache = ctx.api, ctx.brain_id, ctx.types
    result.action = "merge"

    # If match_merge, resolve MATCH variables first
    rows = None
    if query.action == "match_merge":
        rows = await _execute_match(ctx, query, resolved)

    # Process each MERGE node
    for node in query.nodes:
        if node.variable not in query.merge_variables:
            continue
        if node.variable in resolved:
            continue  # Already resolved by MATCH phase

        name = node.properties.get("name")
        if not name:
            raise ValueError(
                f"MERGE requires a name constraint for '{node.variable}'. "
                f"Use MERGE (n {{name: \"value\"}})."
            )

        # Look for it under a thought it links to first: a new thought shows in
        # the graph within about 0.5 s but in the name index only after up to 15 s.
        near, relation = _merge_anchor(query, node.variable, resolved)
        existing = (
            await find_named(api, brain_id, name, near=near, relation=relation)
        ).thoughts

        # Filter by type if specified
        if existing and node.label:
            existing = await _filter_by_type(ctx, existing, node.label)

        if existing:
            # MATCH path — thought exists
            resolved[node.variable] = existing
            if len(existing) > 1:
                result.errors.append(
                    f"MERGE matched {len(existing)} thoughts named '{name}'. "
                    f"Using the first match."
                )
            result.created.append({
                "type": "merge_match",
                "thoughtId": existing[0].id,
                "name": existing[0].name,
            })
            # Apply ON MATCH SET
            if query.on_match_set:
                await _execute_set(
                    api, brain_id, query.on_match_set, type_cache, resolved, result
                )
        else:
            # CREATE path — thought doesn't exist
            type_id = None
            if node.label:
                type_id = await type_cache.resolve(node.label)

            thought_data: dict[str, Any] = {
                "name": name,
                "kind": 1,
                "acType": 0,
            }
            if type_id:
                thought_data["typeId"] = type_id

            created = await create_thought_once(api, brain_id, thought_data)
            thought_id = created.get("id")
            new_thought = Thought.model_validate({
                "id": thought_id,
                "brainId": brain_id,
                "name": name,
                "kind": 1,
                "acType": 0,
                "typeId": type_id,
            })
            resolved[node.variable] = [new_thought]
            result.created.append({
                "type": "merge_create",
                "thoughtId": thought_id,
                "name": name,
            })
            # Apply ON CREATE SET
            if query.on_create_set:
                await _execute_set(
                    api, brain_id, query.on_create_set, type_cache, resolved, result
                )

    # Process MERGE relationships (MATCH ones were read, not written)
    for rel in query.relationships:
        if rel.phase != "merge":
            continue

        source_thoughts = resolved.get(rel.source, [])
        target_thoughts = resolved.get(rel.target, [])

        if not source_thoughts or not target_thoughts:
            continue

        src = source_thoughts[0]
        tgt = target_thoughts[0]

        # Check if link already exists, by pair from the command store (the
        # graph lags)
        relation = _RELATION_MAP.get(rel.rel_types[0], 1)
        try:
            link = await api.get_link_between(brain_id, src.id, tgt.id)
            link_exists = link is not None and _links_as(link, src.id, relation)
        except TheBrainAPIError:
            link_exists = False

        if not link_exists:
            link_data = {
                "thoughtIdA": src.id,
                "thoughtIdB": tgt.id,
                "relation": relation,
            }
            link_result = await api.create_link(brain_id, link_data)
            result.created.append({
                "type": "merge_create_link",
                "linkId": link_result.get("id"),
                "from": src.name,
                "to": tgt.name,
                "relation": rel.rel_types[0],
            })
        else:
            result.created.append({
                "type": "merge_match_link",
                "from": src.name,
                "to": tgt.name,
                "relation": rel.rel_types[0],
            })
    return rows


async def _execute_delete(
    api: TheBrainAPI,
    brain_id: str,
    query: BrainQuery,
    type_cache: _TypeCache,
    resolved: dict[str, list[Thought]],
    result: QueryResult,
) -> None:
    """Execute DELETE: remove thoughts and/or relationships.

    Two-phase execution:
    - Default (confirm_delete=False): dry-run preview showing what would be deleted.
    - Confirmed (confirm_delete=True): actually delete the targets.
    """
    delete_clause = query.delete_clause
    if not delete_clause:
        return

    # Reject SET + DELETE in same query
    if query.set_clause:
        raise ValueError("SET and DELETE cannot be used in the same query.")

    # Collect deletion targets
    thoughts_to_delete: list[tuple[str, Thought]] = []
    link_rels_to_delete: list[tuple[str, RelPattern]] = []

    for var in delete_clause.variables:
        if var in query.rel_variables:
            link_rels_to_delete.append((var, query.rel_variables[var]))
        elif var in resolved:
            for thought in resolved[var]:
                thoughts_to_delete.append((var, thought))
        else:
            raise ValueError(
                f"Variable '{var}' referenced in DELETE but not defined in MATCH."
            )

    # Enforce batch limit for thoughts
    if len(thoughts_to_delete) > MAX_DELETE_BATCH:
        raise ValueError(
            f"DELETE would affect {len(thoughts_to_delete)} thoughts "
            f"(max {MAX_DELETE_BATCH}). "
            f"Narrow the MATCH to reduce the target set."
        )

    # Preview mode (dry-run)
    if not query.confirm_delete:
        result.action = "match_delete_preview"
        for var, thought in thoughts_to_delete:
            result.deleted.append({
                "type": "thought_preview",
                "thoughtId": thought.id,
                "name": thought.name,
                "variable": var,
            })
        for var, rel in link_rels_to_delete:
            source_thoughts = resolved.get(rel.source, [])
            target_thoughts = resolved.get(rel.target, [])
            for src in source_thoughts:
                for tgt in target_thoughts:
                    result.deleted.append({
                        "type": "link_preview",
                        "from": src.name,
                        "to": tgt.name,
                        "relation": rel.rel_types[0],
                        "variable": var,
                    })
        return

    # Confirmed mode — execute deletions
    result.action = "match_delete"

    # Delete links first (before deleting thoughts that may be endpoints)
    for var, rel in link_rels_to_delete:
        source_thoughts = resolved.get(rel.source, [])
        target_thoughts = resolved.get(rel.target, [])
        target_ids = {t.id for t in target_thoughts}
        rel_int = _RELATION_MAP.get(rel.rel_types[0])

        for src in source_thoughts:
            try:
                graph = await api.get_thought_graph(brain_id, src.id)
                if graph.links:
                    for link in graph.links:
                        if link.relation != rel_int:
                            continue
                        other_id = (
                            link.thought_id_b
                            if link.thought_id_a == src.id
                            else link.thought_id_a
                        )
                        if other_id in target_ids:
                            other_name = next(
                                (t.name for t in target_thoughts if t.id == other_id),
                                "?",
                            )
                            try:
                                await api.delete_link_verified(brain_id, link.id)
                            except TheBrainAPIError as del_err:
                                # Link exists but API won't delete it
                                result.errors.append(
                                    f"Cannot delete link {link.id} "
                                    f"from '{src.name}' to '{other_name}': {del_err}"
                                )
                                result.success = False
                                continue
                            result.deleted.append({
                                "type": "link",
                                "linkId": link.id,
                                "from": src.name,
                                "to": other_name,
                                "relation": rel.rel_types[0],
                            })
            except TheBrainAPIError as e:
                result.errors.append(
                    f"Failed to delete link from '{src.name}': {e}"
                )
                result.success = False

    # Delete thoughts
    for var, thought in thoughts_to_delete:
        try:
            await api.delete_thought(brain_id, thought.id)
            result.deleted.append({
                "type": "thought",
                "thoughtId": thought.id,
                "name": thought.name,
            })
        except TheBrainAPIError as e:
            result.errors.append(
                f"Failed to delete thought '{thought.name}': {e}"
            )
            result.success = False
