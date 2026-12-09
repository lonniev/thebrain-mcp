"""BrainQuery parser — converts BrainQuery strings into IR dataclasses."""

from __future__ import annotations

import re

from lark import Lark, Transformer, v_args
from lark import exceptions as lark_exceptions
from lark.lexer import PatternStr

from thebrain_mcp.brainquery.ir import (
    MAX_HOP_DEPTH,
    QUERYABLE_PROPERTIES,
    SETTABLE_PROPERTIES,
    BrainQuery,
    DeleteClause,
    ExistenceCondition,
    NodePattern,
    PropertyAssignment,
    RelPattern,
    ReturnField,
    SetClause,
    TypeAssignment,
    WhereAnd,
    WhereClause,
    WhereNot,
    WhereOr,
    WhereXor,
)
from thebrain_mcp.brainquery.regex import RegexError, compile_name_regex

# ---------------------------------------------------------------------------
# Lark grammar
# ---------------------------------------------------------------------------

_GRAMMAR = r"""
    start: match_query | create_query | match_create_query
         | merge_query | match_merge_query | match_delete_query

    match_query: match_clause where_clause? set_clause? return_clause
    create_query: create_clause
    match_create_query: match_clause create_clause

    merge_query: merge_clause on_create_clause? on_match_clause? return_clause?
    match_merge_query: match_clause merge_clause on_create_clause? on_match_clause? return_clause?

    match_delete_query: match_clause where_clause? delete_clause

    match_clause: "MATCH"i pattern_list
    create_clause: "CREATE"i pattern_list
    merge_clause: "MERGE"i pattern_list

    pattern_list: pattern ("," pattern)*

    pattern: node_pattern (rel_pattern node_pattern)*

    node_pattern: "(" VARIABLE (":" TYPE_LABEL)? ("{" property_map "}")? ")"

    rel_pattern: "-->"                  -> rel_any_arrow
              | "-[" rel_body? "]->"    -> rel_out
              | "<-[" rel_body? "]-"    -> rel_in
              | "-[" rel_body? "]-"     -> rel_both
    rel_body: VARIABLE ":" relation_types hop_spec?    -> body_named
            | ":" relation_types hop_spec?             -> body_typed
            | hop_spec                                 -> body_hops
            | VARIABLE hop_spec?                       -> body_variable
    relation_types: REL_TYPE ("|" REL_TYPE)*
    hop_spec: "*" INT ".." INT  -> hop_range
            | "*" INT           -> hop_fixed

    property_map: property ("," property)*
    property: "name"i ":" STRING -> name_property
            | "id"i ":" STRING   -> id_property

    where_clause: "WHERE"i or_expr
    or_expr: xor_expr (_OR xor_expr)*
    xor_expr: and_expr (_XOR and_expr)*
    and_expr: not_expr (_AND not_expr)*
    not_expr: _NOT not_expr -> where_not
            | where_atom
    where_atom: "(" or_expr ")" -> where_paren
              | VARIABLE "." VARIABLE _IS _NOT _NULL -> is_not_null
              | VARIABLE "." VARIABLE _IS _NULL -> is_null
              | VARIABLE "." "name"i where_op STRING
              | VARIABLE "." "id"i "=" STRING -> id_equals
    where_op: "=" -> eq_op
            | "CONTAINS"i -> contains_op
            | "STARTS"i "WITH"i -> starts_with_op
            | "ENDS"i "WITH"i -> ends_with_op
            | "=~" -> regex_op
            | "SIMILAR"i -> similar_op
    _OR: /OR/i
    _XOR: /XOR/i
    _AND: /AND/i
    _NOT: /NOT/i
    _IS: /IS/i
    _NULL: /NULL/i

    set_clause: "SET"i set_item ("," set_item)*
    on_create_clause: _ON _CREATE "SET"i set_item ("," set_item)*
    on_match_clause: _ON _MATCH_KW "SET"i set_item ("," set_item)*
    _ON: /ON/i
    _CREATE: /CREATE/i
    _MATCH_KW: /MATCH/i
    set_item: VARIABLE "." VARIABLE "=" _NULL -> set_null
            | VARIABLE "." VARIABLE "=" STRING -> set_property
            | VARIABLE ":" VARIABLE -> set_type

    delete_clause: _DETACH? _DELETE delete_var_list
    _DETACH: /DETACH/i
    _DELETE: /DELETE/i
    delete_var_list: VARIABLE ("," VARIABLE)*

    return_clause: "RETURN"i return_item ("," return_item)*
    return_item: VARIABLE ("." FIELD_NAME)?

    VARIABLE: /[a-zA-Z_][a-zA-Z0-9_]*/
    TYPE_LABEL: /[a-zA-Z_][a-zA-Z0-9_ ]*/
    REL_TYPE: "CHILD"i | "PARENT"i | "JUMP"i | "SIBLING"i
    FIELD_NAME: "name"i | "id"i
    STRING: "\"" /[^"]*/ "\""

    %import common.WS
    %import common.INT
    %ignore WS
    %ignore /--(?!>)[^\n]*/
"""

_parser = Lark(_GRAMMAR, parser="earley", ambiguity="resolve")

# How a syntax error names what it expected: Lark's terminal names (EQUAL,
# __ANON_4, _IS…) mean nothing to a caller, so name each by its text.
_TERMINAL_DESCRIPTIONS = {
    "VARIABLE": "a variable name",
    "TYPE_LABEL": "a type label",
    "REL_TYPE": "CHILD, PARENT, JUMP or SIBLING",
    "FIELD_NAME": "name or id",
    "STRING": 'a "quoted string"',
    "INT": "a number",
    "COMMA": "a comma",
}


_TERMINALS = {t.name: t for t in _parser.terminals}


def _terminal_text(name: str) -> str:
    if name in _TERMINAL_DESCRIPTIONS:
        return _TERMINAL_DESCRIPTIONS[name]
    terminal = _TERMINALS[name]
    if isinstance(terminal.pattern, PatternStr):
        return terminal.pattern.value
    # Keyword terminals such as _OR are /OR/i: the word itself.
    return terminal.pattern.value if terminal.pattern.value.isalpha() else name


def _describe_syntax_error(query: str, error: lark_exceptions.UnexpectedInput) -> str:
    expected = getattr(error, "expected", None) or getattr(error, "allowed", None) or set()
    wanted = ", ".join(sorted({_terminal_text(name) for name in expected}))
    where = (
        "at the end of the query" if error.line < 0
        else f"at line {error.line}, column {error.column}"
    )
    return (
        f"Syntax error {where}:\n"
        f"{error.get_context(query)}"
        + (f"Expected one of: {wanted}\n" if wanted else "")
        + "See BRAINQUERY.md for supported syntax."
    )

# ---------------------------------------------------------------------------
# Unsupported syntax detection
# ---------------------------------------------------------------------------

_UNSUPPORTED = {
    "OPTIONAL": "Run two separate queries instead.",
    "UNION": "Run queries independently.",
    "COUNT": "Use get_brain_stats for counts.",
    "COLLECT": "Aggregations are not supported.",
    "WITH": "Multi-part queries are not supported.",
}

# Cypher RETURN modifiers BrainQuery does not have, checked after RETURN only.
_RETURN_MODIFIERS = {
    "DISTINCT": "Each variable already lists a thought once.",
    "ORDER BY": "Results are unordered; sort them after the query.",
    "SKIP": "Paging is not supported; narrow the MATCH instead.",
    "LIMIT": "Paging is not supported; narrow the MATCH instead.",
    "AS": "Aliases are not supported; RETURN n, n.name or n.id.",
}

_RETURN_FIELDS = ("name", "id")


def _check_unsupported(query: str) -> None:
    """Check for unsupported Cypher syntax and give plain-language errors."""
    # Strip quoted strings so keywords inside string literals are ignored
    stripped = re.sub(r'"[^"]*"', '', query)
    # "--" starts a comment, so a bare (a)--(b) or (a)<--(b) would vanish into one.
    if re.search(r"\)\s*<?--(?!>)\s*\(", stripped):
        raise BrainQuerySyntaxError(
            "'--' starts a comment in BrainQuery, so it cannot join two nodes. "
            "Write (a)-[]-(b) for an undirected relationship, (a)<-[]-(b) for a "
            "left arrow, or (a)-->(b)."
        )
    stripped = re.sub(r"--(?!>)[^\n]*", "", stripped)
    for op in ("<>", "!="):
        if op in stripped:
            raise BrainQuerySyntaxError(
                f"'{op}' is not supported. Negate an equality instead: "
                f'WHERE NOT n.name = "value".'
            )
    upper = re.sub(r"\b(STARTS|ENDS)\s+WITH\b", "", stripped.upper())
    for keyword, suggestion in _UNSUPPORTED.items():
        if re.search(rf"\b{keyword}\b", upper):
            raise BrainQuerySyntaxError(
                f"'{keyword}' is not supported in BrainQuery. {suggestion}"
            )
    returned = re.search(r"\bRETURN\b(.*)", stripped, re.IGNORECASE | re.DOTALL)
    if returned:
        _check_return(returned.group(1))
    # Reject unbounded variable-length paths (bare * or *N.. without upper bound)
    if re.search(r'\*\s*\]', query):
        raise BrainQuerySyntaxError(
            "Unbounded variable-length paths (*) are not allowed. "
            f"Use *N (fixed hops) or *N..M (range, max upper bound {MAX_HOP_DEPTH})."
        )
    if re.search(r'\*\s*\d+\s*\.\.\s*\]', query):
        raise BrainQuerySyntaxError(
            "Unbounded variable-length paths (*N..) are not allowed. "
            f"Provide an explicit upper bound: *N..M (max {MAX_HOP_DEPTH})."
        )


def _check_return(clause: str) -> None:
    """Plain-language errors for what RETURN cannot do."""
    upper = clause.upper()
    for modifier, suggestion in _RETURN_MODIFIERS.items():
        words = r"\s+".join(modifier.split())
        if re.search(rf"\b{words}\b", upper):
            raise BrainQuerySyntaxError(
                f"'{modifier}' is not supported in RETURN. {suggestion}"
            )
    for variable, prop in re.findall(r"\b([A-Za-z_]\w*)\s*\.\s*([A-Za-z_]\w*)", clause):
        if prop.lower() not in _RETURN_FIELDS:
            raise BrainQuerySyntaxError(
                f"RETURN {variable}.{prop} is not supported. RETURN {variable}.name, "
                f"{variable}.id, or {variable} for the whole thought (id, name, label "
                f"and typeId)."
            )


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BrainQuerySyntaxError(Exception):
    """Raised when a BrainQuery string cannot be parsed."""


def _check_written(rel: RelPattern, what: str, example: str) -> None:
    """A relationship that is written needs one relation type and a forward arrow."""
    if rel.rel_types is None or len(rel.rel_types) != 1:
        raise BrainQuerySyntaxError(
            f"{what} requires exactly one relation type. "
            f"Use {example} instead of a wildcard or union like --> or -[:CHILD|JUMP]->."
        )
    if rel.direction != "out":
        raise BrainQuerySyntaxError(
            f"{what} needs a forward arrow: write (a){example}(b), with the "
            f"relationship pointing from source to target. Left (<-[]-) and "
            f"undirected (-[]-) arrows are for MATCH only."
        )


# ---------------------------------------------------------------------------
# Tree transformer → IR
# ---------------------------------------------------------------------------


@v_args(inline=True)
class _BrainQueryTransformer(Transformer):
    """Transform the Lark parse tree into BrainQuery IR dataclasses."""

    def STRING(self, token):  # noqa: N802
        # Strip surrounding quotes
        return str(token)[1:-1]

    def VARIABLE(self, token):  # noqa: N802
        return str(token)

    def TYPE_LABEL(self, token):  # noqa: N802
        return str(token).strip()

    def REL_TYPE(self, token):  # noqa: N802
        return str(token).upper()

    def FIELD_NAME(self, token):  # noqa: N802
        return str(token).lower()

    def name_property(self, value):
        return ("name", value)

    def id_property(self, value):
        return ("id", value)

    def property_map(self, *props):
        return dict(props)

    def node_pattern(self, *args):
        variable = args[0]
        label = None
        properties = {}
        for arg in args[1:]:
            if isinstance(arg, str):
                label = arg
            elif isinstance(arg, dict):
                properties = arg
        return NodePattern(variable=variable, label=label, properties=properties)

    def hop_range(self, min_val, max_val):
        return (int(min_val), int(max_val))

    def hop_fixed(self, n):
        val = int(n)
        return (val, val)

    def relation_types(self, *types):
        return list(types)

    # A relationship is (rel_types, min_hops, max_hops, variable, direction);
    # rel_types None is the wildcard.

    def body_named(self, var_name, rel_types_list, hop_spec=(1, 1)):
        return (rel_types_list, *hop_spec, var_name)

    def body_typed(self, rel_types_list, hop_spec=(1, 1)):
        return (rel_types_list, *hop_spec, None)

    def body_hops(self, hop_spec):
        return (None, *hop_spec, None)

    def body_variable(self, var_name, hop_spec=(1, 1)):
        return (None, *hop_spec, var_name)

    def rel_any_arrow(self):
        return (None, 1, 1, None, "out")

    def rel_out(self, body=(None, 1, 1, None)):
        return (*body, "out")

    def rel_in(self, body=(None, 1, 1, None)):
        return (*body, "in")

    def rel_both(self, body=(None, 1, 1, None)):
        return (*body, "both")

    def pattern(self, *args):
        if len(args) == 1:
            return [(args[0], None, None)]  # node only, wrapped in list
        # Chain: node, rel_info, node [, rel_info, node]*
        segments = []
        for i in range(0, len(args) - 2, 2):
            segments.append((args[i], args[i + 1], args[i + 2]))
        return segments

    def pattern_list(self, *patterns):
        flat = []
        for p in patterns:
            flat.extend(p)
        return flat

    def match_clause(self, patterns):
        return ("match", patterns)

    def create_clause(self, patterns):
        return ("create", patterns)

    def eq_op(self):
        return "="

    def contains_op(self):
        return "CONTAINS"

    def starts_with_op(self):
        return "STARTS WITH"

    def ends_with_op(self):
        return "ENDS WITH"

    def regex_op(self):
        return "=~"

    def similar_op(self):
        return "SIMILAR"

    def or_expr(self, *args):
        if len(args) == 1:
            return args[0]
        return WhereOr(operands=list(args))

    def xor_expr(self, *args):
        if len(args) == 1:
            return args[0]
        return WhereXor(operands=list(args))

    def and_expr(self, *args):
        if len(args) == 1:
            return args[0]
        return WhereAnd(operands=list(args))

    def not_expr(self, inner):
        # Passthrough when not_expr matches where_atom (no NOT prefix)
        return inner

    def where_not(self, inner):
        return WhereNot(operand=inner)

    def where_paren(self, inner):
        return inner

    def _normalize_property(self, token: str) -> str:
        canonical = QUERYABLE_PROPERTIES.get(token.lower())
        if canonical is None:
            valid = ", ".join(sorted(QUERYABLE_PROPERTIES.values()))
            raise BrainQuerySyntaxError(
                f"Unknown property '{token}'. "
                f"Valid properties for IS NULL/IS NOT NULL: {valid}"
            )
        return canonical

    def is_null(self, variable, prop_name):
        return ExistenceCondition(
            variable=variable,
            property=self._normalize_property(prop_name),
            negated=False,
        )

    def is_not_null(self, variable, prop_name):
        return ExistenceCondition(
            variable=variable,
            property=self._normalize_property(prop_name),
            negated=True,
        )

    def where_atom(self, variable, op, value):
        if op == "=~":
            try:
                compile_name_regex(value)
            except RegexError as e:
                raise BrainQuerySyntaxError(str(e)) from e
        return WhereClause(variable=variable, field="name", operator=op, value=value)

    def id_equals(self, variable, value):
        return WhereClause(variable=variable, field="id", operator="=", value=value)

    def _normalize_set_property(self, token: str) -> str:
        canonical = QUERYABLE_PROPERTIES.get(token.lower())
        if canonical is None:
            valid = ", ".join(sorted(SETTABLE_PROPERTIES.keys()))
            raise BrainQuerySyntaxError(
                f"Unknown property '{token}'. "
                f"Settable properties: {valid}"
            )
        if canonical not in SETTABLE_PROPERTIES:
            raise BrainQuerySyntaxError(
                f"Property '{canonical}' is not settable via SET. "
                f"Settable properties: {', '.join(sorted(SETTABLE_PROPERTIES.keys()))}"
            )
        return canonical

    def set_property(self, variable, prop_name, value):
        return PropertyAssignment(
            variable=variable,
            property=self._normalize_set_property(prop_name),
            value=value,
        )

    def set_null(self, variable, prop_name):
        return PropertyAssignment(
            variable=variable,
            property=self._normalize_set_property(prop_name),
            value=None,
        )

    def set_type(self, variable, type_name):
        return TypeAssignment(variable=variable, type_name=type_name)

    def set_item(self, item):
        return item

    def set_clause(self, *items):
        return SetClause(assignments=list(items))

    def where_clause(self, expr):
        return expr

    def return_item(self, *args):
        variable = args[0]
        field_name = args[1] if len(args) > 1 else None
        return ReturnField(variable=variable, field=field_name)

    def return_clause(self, *items):
        return list(items)

    def _build_query(self, action, match_patterns=None, create_patterns=None,
                     merge_patterns=None, where=None, set_cl=None,
                     delete_cl=None, on_create=None, on_match=None,
                     returns=None):
        nodes = []
        rels = []
        seen_vars = set()
        match_variables: set[str] = set()
        merge_variables: set[str] = set()
        rel_variables: dict[str, RelPattern] = {}
        phase_variables = {"match": match_variables, "merge": merge_variables}

        def add_node(node: NodePattern, phase: str) -> None:
            if node.variable not in seen_vars:
                nodes.append(node)
                seen_vars.add(node.variable)
            if phase in phase_variables:
                phase_variables[phase].add(node.variable)
            if phase != "match" and "id" in node.properties:
                raise BrainQuerySyntaxError(
                    f"{phase.upper()} cannot set an id: TheBrain assigns ids. "
                    f"MATCH the thought by id first, then use its variable."
                )

        def process_patterns(patterns, phase: str) -> None:
            for node_a, rel_info, node_b in patterns:
                add_node(node_a, phase)
                if rel_info and node_b:
                    add_node(node_b, phase)
                    rel_types_val, min_hops, max_hops, rel_var, direction = rel_info
                    rel = RelPattern(
                        rel_types=rel_types_val,
                        source=node_a.variable,
                        target=node_b.variable,
                        min_hops=min_hops,
                        max_hops=max_hops,
                        variable=rel_var,
                        direction=direction,
                        phase=phase,
                    )
                    rels.append(rel)
                    if rel_var:
                        rel_variables[rel_var] = rel

        if match_patterns:
            process_patterns(match_patterns, "match")
        if merge_patterns:
            process_patterns(merge_patterns, "merge")
        if create_patterns:
            process_patterns(create_patterns, "create")

        # Validate hop bounds
        for rel in rels:
            if rel.min_hops < 1:
                raise BrainQuerySyntaxError(
                    f"Minimum hop count must be >= 1, got {rel.min_hops}."
                )
            if rel.max_hops < rel.min_hops:
                raise BrainQuerySyntaxError(
                    f"Maximum hops ({rel.max_hops}) must be >= minimum ({rel.min_hops})."
                )
            if rel.max_hops > MAX_HOP_DEPTH:
                raise BrainQuerySyntaxError(
                    f"Maximum hop depth is {MAX_HOP_DEPTH}, got {rel.max_hops}."
                )

        # Validate the relationships a query writes: exactly one explicit relation
        # type, written forward. MATCH relationships only read and may be anything.
        for rel in rels:
            if rel.phase in ("create", "merge"):
                _check_written(rel, rel.phase.upper(), "-[:CHILD]->")
        if action == "match_delete" and delete_cl:
            for var in delete_cl.variables:
                if var in rel_variables:
                    _check_written(
                        rel_variables[var], f"DELETE relationship variable '{var}'",
                        f"-[{var}:CHILD]->",
                    )

        return BrainQuery(
            action=action,
            nodes=nodes,
            relationships=rels,
            where_expr=where,
            set_clause=set_cl,
            delete_clause=delete_cl,
            on_create_set=on_create,
            on_match_set=on_match,
            return_fields=returns or [],
            match_variables=match_variables,
            merge_variables=merge_variables,
            rel_variables=rel_variables,
        )

    def match_query(self, *args):
        match = args[0]
        _, patterns = match
        # Remaining args are some combination of: where?, set?, return
        where = None
        set_cl = None
        returns = None
        for arg in args[1:]:
            if isinstance(arg, SetClause):
                set_cl = arg
            elif isinstance(arg, list):
                # return_clause returns a list of ReturnField
                returns = arg
            else:
                # WhereExpression
                where = arg
        return self._build_query("match", match_patterns=patterns,
                                 where=where, set_cl=set_cl, returns=returns)

    def create_query(self, create):
        _, patterns = create
        return self._build_query("create", create_patterns=patterns)

    def match_create_query(self, match, create):
        _, match_patterns = match
        _, create_patterns = create
        return self._build_query("match_create",
                                 match_patterns=match_patterns,
                                 create_patterns=create_patterns)

    def merge_clause(self, patterns):
        return ("merge", patterns)

    def on_create_clause(self, *items):
        return ("on_create", SetClause(assignments=list(items)))

    def on_match_clause(self, *items):
        return ("on_match", SetClause(assignments=list(items)))

    def merge_query(self, *args):
        merge = args[0]
        _, patterns = merge
        on_create = None
        on_match = None
        returns = None
        for arg in args[1:]:
            if isinstance(arg, tuple) and arg[0] == "on_create":
                on_create = arg[1]
            elif isinstance(arg, tuple) and arg[0] == "on_match":
                on_match = arg[1]
            elif isinstance(arg, list):
                returns = arg
        return self._build_query("merge", merge_patterns=patterns,
                                 on_create=on_create, on_match=on_match,
                                 returns=returns)

    def delete_var_list(self, *args):
        return list(args)

    def delete_clause(self, var_list):
        return DeleteClause(variables=var_list)

    def match_delete_query(self, *args):
        match = args[0]
        _, patterns = match
        where = None
        delete_cl = None
        for arg in args[1:]:
            if isinstance(arg, DeleteClause):
                delete_cl = arg
            else:
                where = arg
        return self._build_query("match_delete", match_patterns=patterns,
                                 where=where, delete_cl=delete_cl)

    def match_merge_query(self, *args):
        match = args[0]
        _, match_patterns = match
        merge = args[1]
        _, merge_patterns = merge
        on_create = None
        on_match = None
        returns = None
        for arg in args[2:]:
            if isinstance(arg, tuple) and arg[0] == "on_create":
                on_create = arg[1]
            elif isinstance(arg, tuple) and arg[0] == "on_match":
                on_match = arg[1]
            elif isinstance(arg, list):
                returns = arg
        return self._build_query("match_merge",
                                 match_patterns=match_patterns,
                                 merge_patterns=merge_patterns,
                                 on_create=on_create, on_match=on_match,
                                 returns=returns)

    def start(self, query):
        return query


_transformer = _BrainQueryTransformer()

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse(query: str) -> BrainQuery:
    """Parse a BrainQuery string into a BrainQuery IR.

    Raises BrainQuerySyntaxError on invalid syntax with a helpful message.

    Examples:
        >>> parse('MATCH (n {name: "Test"}) RETURN n')
        BrainQuery(action='match', ...)

        >>> parse('CREATE (n:Person {name: "Alice"})')
        BrainQuery(action='create', ...)
    """
    query = query.strip()
    if not query:
        raise BrainQuerySyntaxError("Empty query.")

    _check_unsupported(query)

    try:
        tree = _parser.parse(query)
        return _transformer.transform(tree)
    except lark_exceptions.UnexpectedInput as e:
        raise BrainQuerySyntaxError(_describe_syntax_error(query, e)) from e
    except lark_exceptions.VisitError as e:
        if isinstance(e.orig_exc, BrainQuerySyntaxError):
            raise e.orig_exc from None
        raise BrainQuerySyntaxError(
            f"Failed to parse query: {e.orig_exc}\n"
            f"See BRAINQUERY.md for supported syntax."
        ) from e
    except Exception as e:
        raise BrainQuerySyntaxError(
            f"Failed to parse query: {e}\n"
            f"See BRAINQUERY.md for supported syntax."
        ) from e
