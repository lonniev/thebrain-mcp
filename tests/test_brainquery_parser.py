"""Tests for BrainQuery parser."""

import pytest

from thebrain_mcp.brainquery import (
    BrainQuery,
    ExistenceCondition,
    NodePattern,
    PropertyAssignment,
    TypeAssignment,
    WhereAnd,
    WhereClause,
    WhereNot,
    WhereOr,
    WhereXor,
    parse,
)
from thebrain_mcp.brainquery.ir import MAX_HOP_DEPTH, ReturnField
from thebrain_mcp.brainquery.parser import BrainQuerySyntaxError

# ---------------------------------------------------------------------------
# Simple node MATCH patterns
# ---------------------------------------------------------------------------


class TestMatchNodePatterns:
    def test_match_by_name(self) -> None:
        q = parse('MATCH (n {name: "Claude Thoughts"}) RETURN n')
        assert q.action == "match"
        assert len(q.nodes) == 1
        assert q.nodes[0].variable == "n"
        assert q.nodes[0].properties == {"name": "Claude Thoughts"}
        assert q.nodes[0].label is None

    def test_match_by_type(self) -> None:
        q = parse("MATCH (n:Person) RETURN n")
        assert q.nodes[0].label == "Person"
        assert q.nodes[0].properties == {}

    def test_match_by_type_and_name(self) -> None:
        q = parse('MATCH (p:Person {name: "Lonnie VanZandt"}) RETURN p')
        assert q.nodes[0].variable == "p"
        assert q.nodes[0].label == "Person"
        assert q.nodes[0].properties == {"name": "Lonnie VanZandt"}

    def test_match_bare_variable(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "test" RETURN n')
        assert q.nodes[0].variable == "n"
        assert q.nodes[0].label is None
        assert q.nodes[0].properties == {}

    def test_multiword_type_label(self) -> None:
        q = parse("MATCH (n:Team Activity) RETURN n")
        assert q.nodes[0].label == "Team Activity"


# ---------------------------------------------------------------------------
# Relationship traversal
# ---------------------------------------------------------------------------


class TestMatchRelationships:
    def test_child_traversal(self) -> None:
        q = parse('MATCH (n {name: "My Thoughts"})-[:CHILD]->(m) RETURN m')
        assert len(q.nodes) == 2
        assert len(q.relationships) == 1
        rel = q.relationships[0]
        assert rel.rel_types == ["CHILD"]
        assert rel.source == "n"
        assert rel.target == "m"

    def test_parent_traversal(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:PARENT]->(p) RETURN p')
        assert q.relationships[0].rel_types == ["PARENT"]

    def test_jump_traversal(self) -> None:
        q = parse('MATCH (n {name: "A"})-[:JUMP]->(j) RETURN j')
        assert q.relationships[0].rel_types == ["JUMP"]

    def test_sibling_traversal(self) -> None:
        q = parse('MATCH (n {name: "T1"})-[:SIBLING]->(s) RETURN s')
        assert q.relationships[0].rel_types == ["SIBLING"]

    def test_case_insensitive_rel_type(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:child]->(m) RETURN m')
        assert q.relationships[0].rel_types == ["CHILD"]


# ---------------------------------------------------------------------------
# Multi-hop chains
# ---------------------------------------------------------------------------


class TestMultiHopChains:
    def test_two_hop_chain(self) -> None:
        q = parse('MATCH (a {name: "Root"})-[:CHILD]->(b)-[:CHILD]->(c) RETURN c')
        assert len(q.nodes) == 3
        assert len(q.relationships) == 2
        assert q.relationships[0].source == "a"
        assert q.relationships[0].target == "b"
        assert q.relationships[1].source == "b"
        assert q.relationships[1].target == "c"

    def test_three_hop_chain(self) -> None:
        q = parse('MATCH (a {name: "R"})-[:CHILD]->(b)-[:JUMP]->(c)-[:PARENT]->(d) RETURN d')
        assert len(q.nodes) == 4
        assert len(q.relationships) == 3
        assert q.relationships[0].rel_types == ["CHILD"]
        assert q.relationships[1].rel_types == ["JUMP"]
        assert q.relationships[2].rel_types == ["PARENT"]

    def test_intermediate_variables_bindable(self) -> None:
        q = parse('MATCH (a {name: "R"})-[:CHILD]->(b)-[:CHILD]->(c) RETURN b, c')
        assert len(q.return_fields) == 2
        assert q.return_fields[0].variable == "b"
        assert q.return_fields[1].variable == "c"

    def test_chain_no_duplicate_nodes(self) -> None:
        q = parse('MATCH (a {name: "R"})-[:CHILD]->(b)-[:CHILD]->(c) RETURN c')
        var_names = [n.variable for n in q.nodes]
        assert var_names == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# Variable-length paths
# ---------------------------------------------------------------------------


class TestVariableLengthPaths:
    def test_fixed_hops(self) -> None:
        q = parse('MATCH (n {name: "Root"})-[:CHILD*2]->(m) RETURN m')
        assert len(q.relationships) == 1
        assert q.relationships[0].min_hops == 2
        assert q.relationships[0].max_hops == 2

    def test_range_hops(self) -> None:
        q = parse('MATCH (n {name: "Root"})-[:CHILD*1..3]->(m) RETURN m')
        assert q.relationships[0].min_hops == 1
        assert q.relationships[0].max_hops == 3

    def test_single_hop_default(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(m) RETURN m')
        assert q.relationships[0].min_hops == 1
        assert q.relationships[0].max_hops == 1

    def test_rejects_unbounded_star(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Unbounded"):
            parse('MATCH (n)-[:CHILD*]->(m) RETURN m')

    def test_rejects_unbounded_range(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Unbounded"):
            parse('MATCH (n)-[:CHILD*2..]->(m) RETURN m')

    @pytest.mark.parametrize("hops", ["*", "*2.."])
    def test_unbounded_errors_name_the_cap(self, hops: str) -> None:
        with pytest.raises(BrainQuerySyntaxError, match=f"max (upper bound )?{MAX_HOP_DEPTH}"):
            parse(f'MATCH (n {{name: "R"}})-[:CHILD{hops}]->(m) RETURN m')

    def test_rejects_exceeding_max_depth(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Maximum hop depth"):
            parse('MATCH (n {name: "R"})-[:CHILD*1..10]->(m) RETURN m')

    def test_rejects_min_greater_than_max(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="must be >="):
            parse('MATCH (n {name: "R"})-[:CHILD*3..1]->(m) RETURN m')

    def test_variable_length_with_chain(self) -> None:
        q = parse('MATCH (a {name: "R"})-[:CHILD*2]->(b)-[:JUMP]->(c) RETURN c')
        assert q.relationships[0].min_hops == 2
        assert q.relationships[0].max_hops == 2
        assert q.relationships[1].min_hops == 1
        assert q.relationships[1].max_hops == 1


# ---------------------------------------------------------------------------
# Wildcard & Union Relations
# ---------------------------------------------------------------------------


class TestWildcardUnionRelations:
    def test_any_arrow_single_hop(self) -> None:
        """-->: wildcard single hop, no variable."""
        q = parse('MATCH (n {name: "X"})-->(m) RETURN m')
        assert len(q.relationships) == 1
        rel = q.relationships[0]
        assert rel.rel_types is None
        assert rel.min_hops == 1
        assert rel.max_hops == 1
        assert rel.variable is None

    def test_empty_bracket_single_hop(self) -> None:
        """-[]->: wildcard single hop, explicit empty brackets."""
        q = parse('MATCH (n {name: "X"})-[]->(m) RETURN m')
        assert q.relationships[0].rel_types is None
        assert q.relationships[0].min_hops == 1
        assert q.relationships[0].max_hops == 1

    def test_wildcard_variable_length(self) -> None:
        """-[*1..3]->: wildcard with variable-length hops."""
        q = parse('MATCH (n {name: "X"})-[*1..3]->(m) RETURN m')
        assert q.relationships[0].rel_types is None
        assert q.relationships[0].min_hops == 1
        assert q.relationships[0].max_hops == 3

    def test_wildcard_fixed_hops(self) -> None:
        """-[*2]->: wildcard with fixed hops."""
        q = parse('MATCH (n {name: "X"})-[*2]->(m) RETURN m')
        assert q.relationships[0].rel_types is None
        assert q.relationships[0].min_hops == 2
        assert q.relationships[0].max_hops == 2

    def test_union_single_hop(self) -> None:
        """-[:CHILD|JUMP]->: union of two types, single hop."""
        q = parse('MATCH (n {name: "X"})-[:CHILD|JUMP]->(m) RETURN m')
        rel = q.relationships[0]
        assert rel.rel_types == ["CHILD", "JUMP"]
        assert rel.min_hops == 1
        assert rel.max_hops == 1

    def test_union_variable_length(self) -> None:
        """-[:CHILD|JUMP*1..2]->: union with variable-length."""
        q = parse('MATCH (n {name: "X"})-[:CHILD|JUMP*1..2]->(m) RETURN m')
        rel = q.relationships[0]
        assert rel.rel_types == ["CHILD", "JUMP"]
        assert rel.min_hops == 1
        assert rel.max_hops == 2

    def test_union_three_types(self) -> None:
        """-[:CHILD|JUMP|SIBLING]->: union of three types."""
        q = parse('MATCH (n {name: "X"})-[:CHILD|JUMP|SIBLING]->(m) RETURN m')
        assert q.relationships[0].rel_types == ["CHILD", "JUMP", "SIBLING"]

    def test_union_all_four_types(self) -> None:
        """-[:CHILD|PARENT|JUMP|SIBLING]->: union of all four types."""
        q = parse('MATCH (n {name: "X"})-[:CHILD|PARENT|JUMP|SIBLING]->(m) RETURN m')
        assert q.relationships[0].rel_types == ["CHILD", "PARENT", "JUMP", "SIBLING"]

    def test_union_case_insensitive(self) -> None:
        """Union types are case-insensitive."""
        q = parse('MATCH (n {name: "X"})-[:child|jump]->(m) RETURN m')
        assert q.relationships[0].rel_types == ["CHILD", "JUMP"]

    def test_single_type_backward_compat(self) -> None:
        """Single type -[:CHILD]-> produces rel_types = ['CHILD']."""
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(m) RETURN m')
        assert q.relationships[0].rel_types == ["CHILD"]

    def test_named_variable_with_wildcard(self) -> None:
        """-[r]->: named variable binding, wildcard type (MATCH context)."""
        q = parse('MATCH (a {name: "A"})-[r]->(b) RETURN b')
        assert q.relationships[0].variable == "r"
        assert q.relationships[0].rel_types is None

    def test_named_variable_with_wildcard_hops(self) -> None:
        """-[r*1..2]->: named variable binding, wildcard type, var-length."""
        q = parse('MATCH (a {name: "A"})-[r*1..2]->(b) RETURN b')
        assert q.relationships[0].variable == "r"
        assert q.relationships[0].rel_types is None
        assert q.relationships[0].min_hops == 1
        assert q.relationships[0].max_hops == 2

    def test_named_variable_with_union(self) -> None:
        """-[r:CHILD|JUMP]->: named variable binding, union types."""
        q = parse('MATCH (a {name: "A"})-[r:CHILD|JUMP]->(b) RETURN b')
        assert q.relationships[0].variable == "r"
        assert q.relationships[0].rel_types == ["CHILD", "JUMP"]

    def test_wildcard_in_chain(self) -> None:
        """Wildcard in multi-hop chain."""
        q = parse('MATCH (a {name: "R"})-->(b)-->(c) RETURN c')
        assert len(q.relationships) == 2
        assert q.relationships[0].rel_types is None
        assert q.relationships[1].rel_types is None

    def test_mixed_wildcard_and_typed_chain(self) -> None:
        """Mix wildcard and specific types in a chain."""
        q = parse('MATCH (a {name: "R"})-->(b)-[:CHILD]->(c) RETURN c')
        assert q.relationships[0].rel_types is None
        assert q.relationships[1].rel_types == ["CHILD"]

    def test_create_rejects_wildcard(self) -> None:
        """CREATE with wildcard relation is rejected."""
        with pytest.raises(BrainQuerySyntaxError, match="exactly one relation type"):
            parse('MATCH (p {name: "X"}) CREATE (p)-->(n {name: "Y"})')

    def test_create_rejects_union(self) -> None:
        """CREATE with union relation is rejected."""
        with pytest.raises(BrainQuerySyntaxError, match="exactly one relation type"):
            parse('MATCH (p {name: "X"}) CREATE (p)-[:CHILD|JUMP]->(n {name: "Y"})')

    def test_merge_rejects_wildcard(self) -> None:
        """MERGE with wildcard relation is rejected."""
        with pytest.raises(BrainQuerySyntaxError, match="exactly one relation type"):
            parse('MATCH (a {name: "X"}) MERGE (a)-->(b {name: "Y"})')

    def test_delete_rel_rejects_wildcard(self) -> None:
        """DELETE with wildcard relationship variable is rejected."""
        with pytest.raises(BrainQuerySyntaxError, match="exactly one relation type"):
            parse('MATCH (a {name: "A"})-[r]->(b) DELETE r')

    def test_wildcard_with_where(self) -> None:
        """Wildcard traversal combined with WHERE filter."""
        q = parse(
            'MATCH (n {name: "X"})-->(m) '
            'WHERE m.name CONTAINS "Y" RETURN m'
        )
        assert q.relationships[0].rel_types is None
        assert q.where_expr is not None

    def test_wildcard_with_type_filter(self) -> None:
        """Wildcard traversal combined with type label."""
        q = parse('MATCH (n {name: "X"})-->(m:Person) RETURN m')
        assert q.relationships[0].rel_types is None
        assert q.nodes[1].label == "Person"


# ---------------------------------------------------------------------------
# WHERE clause
# ---------------------------------------------------------------------------


class TestWhereClause:
    def test_where_equals(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "Claude Thoughts" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        w = q.where_expr
        assert w.variable == "n"
        assert w.field == "name"
        assert w.operator == "="
        assert w.value == "Claude Thoughts"

    def test_where_contains(self) -> None:
        q = parse('MATCH (n) WHERE n.name CONTAINS "MCP" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "CONTAINS"
        assert q.where_expr.value == "MCP"

    def test_where_with_typed_node(self) -> None:
        q = parse('MATCH (n:Person) WHERE n.name CONTAINS "Van" RETURN n')
        assert q.nodes[0].label == "Person"
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.value == "Van"

    def test_case_insensitive_contains(self) -> None:
        q = parse('MATCH (n) WHERE n.name contains "test" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "CONTAINS"

    def test_starts_with(self) -> None:
        q = parse('MATCH (n) WHERE n.name STARTS WITH "MCP" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "STARTS WITH"
        assert q.where_expr.value == "MCP"

    def test_ends_with(self) -> None:
        q = parse('MATCH (n) WHERE n.name ENDS WITH "Server" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "ENDS WITH"
        assert q.where_expr.value == "Server"

    def test_regex(self) -> None:
        q = parse('MATCH (n) WHERE n.name =~ ".*Claude" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "=~"
        assert q.where_expr.value == ".*Claude"

    def test_similar(self) -> None:
        q = parse('MATCH (n) WHERE n.name SIMILAR "Claude" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "SIMILAR"
        assert q.where_expr.value == "Claude"

    def test_a_flag_group_after_the_start_says_where_it_goes(self) -> None:
        with pytest.raises(BrainQuerySyntaxError) as info:
            parse('MATCH (n) WHERE n.name =~ ".*[Ww].lsh.*(?i)" RETURN n')
        assert str(info.value) == (
            'Put (?i) at the start of the pattern: use "(?i).*[Ww].lsh.*" '
            'instead of ".*[Ww].lsh.*(?i)".'
        )

    def test_several_misplaced_flags_are_gathered(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match=r'Put \(\?is\) at the start'):
            parse('MATCH (n) WHERE n.name =~ "walsh(?i)(?s)" RETURN n')

    def test_a_malformed_regex_is_a_syntax_error(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match=r"^Invalid regex '\(\[':"):
            parse('MATCH (n) WHERE n.name =~ "([" RETURN n')

    @pytest.mark.parametrize("pattern", ["(a+)+", r"(\w)\1", "(?<=John )Walsh", "(?=x).*"])
    def test_any_other_regex_syntax_parses(self, pattern: str) -> None:
        q = parse(f'MATCH (p {{name: "R"}})-->(n) WHERE n.name =~ "{pattern}" RETURN n')
        assert q.where_expr.value == pattern

    def test_case_insensitive_starts_with(self) -> None:
        q = parse('MATCH (n) WHERE n.name starts with "X" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "STARTS WITH"

    def test_case_insensitive_ends_with(self) -> None:
        q = parse('MATCH (n) WHERE n.name ends with "X" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "ENDS WITH"


# ---------------------------------------------------------------------------
# Compound WHERE (AND / OR)
# ---------------------------------------------------------------------------


class TestCompoundWhere:
    def test_single_condition_backward_compat(self) -> None:
        """A single WHERE condition produces a plain WhereClause, not WhereAnd/Or."""
        q = parse('MATCH (n) WHERE n.name = "X" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.operator == "="

    def test_two_condition_and(self) -> None:
        q = parse('MATCH (n) WHERE n.name CONTAINS "A" AND n.name CONTAINS "B" RETURN n')
        assert isinstance(q.where_expr, WhereAnd)
        assert len(q.where_expr.operands) == 2
        assert all(isinstance(op, WhereClause) for op in q.where_expr.operands)
        assert q.where_expr.operands[0].value == "A"
        assert q.where_expr.operands[1].value == "B"

    def test_three_condition_and(self) -> None:
        q = parse(
            'MATCH (n) WHERE n.name CONTAINS "A" AND n.name CONTAINS "B" '
            'AND n.name CONTAINS "C" RETURN n'
        )
        assert isinstance(q.where_expr, WhereAnd)
        assert len(q.where_expr.operands) == 3

    def test_two_condition_or(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "A" OR n.name = "B" RETURN n')
        assert isinstance(q.where_expr, WhereOr)
        assert len(q.where_expr.operands) == 2
        assert q.where_expr.operands[0].value == "A"
        assert q.where_expr.operands[1].value == "B"

    def test_precedence_and_binds_tighter(self) -> None:
        """A OR B AND C → WhereOr([A, WhereAnd([B, C])])"""
        q = parse(
            'MATCH (n) WHERE n.name = "A" OR n.name = "B" AND n.name = "C" RETURN n'
        )
        assert isinstance(q.where_expr, WhereOr)
        assert len(q.where_expr.operands) == 2
        assert isinstance(q.where_expr.operands[0], WhereClause)
        assert q.where_expr.operands[0].value == "A"
        assert isinstance(q.where_expr.operands[1], WhereAnd)
        assert len(q.where_expr.operands[1].operands) == 2

    def test_parens_override_precedence(self) -> None:
        """(A OR B) AND C → WhereAnd([WhereOr([A, B]), C])"""
        q = parse(
            'MATCH (n) WHERE (n.name = "A" OR n.name = "B") AND n.name = "C" RETURN n'
        )
        assert isinstance(q.where_expr, WhereAnd)
        assert len(q.where_expr.operands) == 2
        assert isinstance(q.where_expr.operands[0], WhereOr)
        assert isinstance(q.where_expr.operands[1], WhereClause)

    def test_nested_parens(self) -> None:
        """((A AND B) OR C)"""
        q = parse(
            'MATCH (n) WHERE (n.name CONTAINS "A" AND n.name CONTAINS "B") '
            'OR n.name = "C" RETURN n'
        )
        assert isinstance(q.where_expr, WhereOr)
        assert isinstance(q.where_expr.operands[0], WhereAnd)
        assert isinstance(q.where_expr.operands[1], WhereClause)

    def test_case_insensitive_and(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "A" and n.name = "B" RETURN n')
        assert isinstance(q.where_expr, WhereAnd)

    def test_case_insensitive_or(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "A" or n.name = "B" RETURN n')
        assert isinstance(q.where_expr, WhereOr)

    def test_multi_variable_and(self) -> None:
        """AND across different variables is allowed."""
        q = parse(
            'MATCH (a {name: "Root"})-[:CHILD]->(b) '
            'WHERE a.name = "Root" AND b.name CONTAINS "X" RETURN b'
        )
        assert isinstance(q.where_expr, WhereAnd)
        assert len(q.where_expr.operands) == 2
        assert q.where_expr.operands[0].variable == "a"
        assert q.where_expr.operands[1].variable == "b"

    def test_not(self) -> None:
        q = parse('MATCH (n) WHERE NOT n.name = "X" RETURN n')
        assert isinstance(q.where_expr, WhereNot)
        assert isinstance(q.where_expr.operand, WhereClause)
        assert q.where_expr.operand.value == "X"

    def test_double_not(self) -> None:
        q = parse('MATCH (n) WHERE NOT NOT n.name = "X" RETURN n')
        assert isinstance(q.where_expr, WhereNot)
        assert isinstance(q.where_expr.operand, WhereNot)
        assert isinstance(q.where_expr.operand.operand, WhereClause)

    def test_not_with_and(self) -> None:
        """n.name =~ "Lonnie" AND NOT n.name CONTAINS "Jr" """
        q = parse(
            'MATCH (n) WHERE n.name =~ "Lonnie" AND NOT n.name CONTAINS "Jr" RETURN n'
        )
        assert isinstance(q.where_expr, WhereAnd)
        assert isinstance(q.where_expr.operands[0], WhereClause)
        assert isinstance(q.where_expr.operands[1], WhereNot)

    def test_not_with_parens(self) -> None:
        """NOT (A OR B)"""
        q = parse(
            'MATCH (n) WHERE NOT (n.name = "A" OR n.name = "B") RETURN n'
        )
        assert isinstance(q.where_expr, WhereNot)
        assert isinstance(q.where_expr.operand, WhereOr)

    def test_case_insensitive_not(self) -> None:
        q = parse('MATCH (n) WHERE not n.name = "X" RETURN n')
        assert isinstance(q.where_expr, WhereNot)

    def test_xor(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "A" XOR n.name = "B" RETURN n')
        assert isinstance(q.where_expr, WhereXor)
        assert len(q.where_expr.operands) == 2

    def test_case_insensitive_xor(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "A" xor n.name = "B" RETURN n')
        assert isinstance(q.where_expr, WhereXor)

    def test_xor_precedence(self) -> None:
        """A OR B XOR C → WhereOr([A, WhereXor([B, C])])"""
        q = parse(
            'MATCH (n) WHERE n.name = "A" OR n.name = "B" XOR n.name = "C" RETURN n'
        )
        assert isinstance(q.where_expr, WhereOr)
        assert isinstance(q.where_expr.operands[0], WhereClause)
        assert isinstance(q.where_expr.operands[1], WhereXor)

    def test_full_precedence_not_and_xor_or(self) -> None:
        """NOT A AND B XOR C OR D parses as ((NOT A AND B) XOR C) OR D
        Actually: NOT > AND > XOR > OR so:
        NOT A AND B → WhereAnd([WhereNot(A), B])
        (WhereAnd([WhereNot(A), B])) XOR C → WhereXor([WhereAnd(...), C])
        WhereXor(...) OR D → WhereOr([WhereXor(...), D])
        """
        q = parse(
            'MATCH (n) WHERE NOT n.name = "A" AND n.name = "B" '
            'XOR n.name = "C" OR n.name = "D" RETURN n'
        )
        assert isinstance(q.where_expr, WhereOr)
        assert isinstance(q.where_expr.operands[1], WhereClause)  # D
        xor = q.where_expr.operands[0]
        assert isinstance(xor, WhereXor)
        assert isinstance(xor.operands[1], WhereClause)  # C
        and_expr = xor.operands[0]
        assert isinstance(and_expr, WhereAnd)
        assert isinstance(and_expr.operands[0], WhereNot)  # NOT A
        assert isinstance(and_expr.operands[1], WhereClause)  # B


# ---------------------------------------------------------------------------
# IS NULL / IS NOT NULL
# ---------------------------------------------------------------------------


class TestIsNullParsing:
    def test_is_null(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.label IS NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.variable == "c"
        assert q.where_expr.property == "label"
        assert q.where_expr.negated is False

    def test_is_not_null(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.label IS NOT NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.variable == "c"
        assert q.where_expr.property == "label"
        assert q.where_expr.negated is True

    def test_typeid_property(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.typeId IS NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.property == "typeId"

    def test_case_insensitive_property(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.typeid IS NOT NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.property == "typeId"

    def test_foreground_color_property(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.foregroundColor IS NOT NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.property == "foregroundColor"

    def test_combined_with_name_condition(self) -> None:
        q = parse(
            'MATCH (n {name: "X"})-[:CHILD]->(c) '
            'WHERE c.label IS NOT NULL AND c.name =~ "Y" RETURN c'
        )
        assert isinstance(q.where_expr, WhereAnd)
        assert isinstance(q.where_expr.operands[0], ExistenceCondition)
        assert isinstance(q.where_expr.operands[1], WhereClause)

    def test_case_insensitive_is_null(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.label is null RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.negated is False

    def test_case_insensitive_is_not_null(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.label is not null RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.negated is True

    def test_invalid_property_rejected(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Unknown property"):
            parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.bogus IS NULL RETURN c')

    def test_name_is_null(self) -> None:
        """name IS NULL is valid syntax (always returns empty in practice)."""
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE c.name IS NULL RETURN c')
        assert isinstance(q.where_expr, ExistenceCondition)
        assert q.where_expr.property == "name"

    def test_not_is_null(self) -> None:
        """NOT c.label IS NULL (via compound NOT)."""
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(c) WHERE NOT c.label IS NULL RETURN c')
        assert isinstance(q.where_expr, WhereNot)
        assert isinstance(q.where_expr.operand, ExistenceCondition)
        assert q.where_expr.operand.negated is False


# ---------------------------------------------------------------------------
# RETURN clause
# ---------------------------------------------------------------------------


class TestReturnClause:
    def test_return_variable(self) -> None:
        q = parse('MATCH (n {name: "X"}) RETURN n')
        assert len(q.return_fields) == 1
        assert q.return_fields[0].variable == "n"
        assert q.return_fields[0].field is None

    def test_return_name_field(self) -> None:
        q = parse('MATCH (n {name: "X"}) RETURN n.name')
        assert q.return_fields[0].field == "name"

    def test_return_id_field(self) -> None:
        q = parse('MATCH (n {name: "X"}) RETURN n.id')
        assert q.return_fields[0].field == "id"

    def test_return_multiple(self) -> None:
        q = parse('MATCH (n {name: "X"})-[:CHILD]->(m) RETURN n, m')
        assert len(q.return_fields) == 2
        assert q.return_fields[0].variable == "n"
        assert q.return_fields[1].variable == "m"

    def test_return_mixed_fields(self) -> None:
        q = parse('MATCH (n {name: "X"}) RETURN n.name, n.id')
        assert q.return_fields[0].field == "name"
        assert q.return_fields[1].field == "id"


# ---------------------------------------------------------------------------
# CREATE queries
# ---------------------------------------------------------------------------


class TestCreateQueries:
    def test_create_standalone(self) -> None:
        q = parse('CREATE (n {name: "New Idea"})')
        assert q.action == "create"
        assert len(q.nodes) == 1
        assert q.nodes[0].properties == {"name": "New Idea"}

    def test_create_typed(self) -> None:
        q = parse('CREATE (n:Concept {name: "New Idea"})')
        assert q.nodes[0].label == "Concept"
        assert q.nodes[0].properties == {"name": "New Idea"}

    def test_create_with_relationship(self) -> None:
        q = parse('CREATE (n)-[:CHILD]->(m {name: "New Child"})')
        assert q.action == "create"
        assert len(q.nodes) == 2
        assert len(q.relationships) == 1
        assert q.relationships[0].rel_types == ["CHILD"]


# ---------------------------------------------------------------------------
# MATCH + CREATE (match_create)
# ---------------------------------------------------------------------------


class TestMatchCreateQueries:
    def test_match_create_child(self) -> None:
        q = parse('MATCH (p {name: "Projects"}) CREATE (p)-[:CHILD]->(n {name: "New Project"})')
        assert q.action == "match_create"
        assert len(q.nodes) == 2
        assert q.nodes[0].properties == {"name": "Projects"}
        assert q.nodes[1].properties == {"name": "New Project"}
        assert q.relationships[0].rel_types == ["CHILD"]
        assert q.relationships[0].source == "p"
        assert q.relationships[0].target == "n"

    def test_match_create_typed(self) -> None:
        q = parse('MATCH (p {name: "Projects"}) CREATE (p)-[:CHILD]->(n:Concept {name: "Idea"})')
        assert q.nodes[1].label == "Concept"

    def test_match_two_create_link(self) -> None:
        q = parse('MATCH (a {name: "Alice"}), (b {name: "Bob"}) CREATE (a)-[:JUMP]->(b)')
        assert q.action == "match_create"
        assert len(q.nodes) == 2
        assert q.nodes[0].properties == {"name": "Alice"}
        assert q.nodes[1].properties == {"name": "Bob"}
        assert q.relationships[0].rel_types == ["JUMP"]

    def test_match_create_sibling(self) -> None:
        q = parse('MATCH (a {name: "T1"}), (b {name: "T2"}) CREATE (a)-[:SIBLING]->(b)')
        assert q.relationships[0].rel_types == ["SIBLING"]


# ---------------------------------------------------------------------------
# Case insensitivity
# ---------------------------------------------------------------------------


class TestCaseInsensitivity:
    def test_lowercase_match(self) -> None:
        q = parse('match (n {name: "X"}) return n')
        assert q.action == "match"

    def test_mixed_case(self) -> None:
        q = parse('Match (n {name: "X"}) Return n')
        assert q.action == "match"

    def test_lowercase_create(self) -> None:
        q = parse('create (n {name: "X"})')
        assert q.action == "create"

    def test_lowercase_where(self) -> None:
        q = parse('MATCH (n) where n.name = "X" RETURN n')
        assert isinstance(q.where_expr, WhereClause)
        assert q.where_expr.value == "X"


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


class TestComments:
    def test_line_comment_ignored(self) -> None:
        q = parse('-- find by name\nMATCH (n {name: "X"}) RETURN n')
        assert q.nodes[0].properties == {"name": "X"}


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_empty_query(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Empty query"):
            parse("")

    def test_whitespace_only(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Empty query"):
            parse("   ")

    def test_delete_requires_match(self) -> None:
        """Standalone DELETE without MATCH is not valid syntax."""
        with pytest.raises(BrainQuerySyntaxError):
            parse('DELETE (n {name: "X"})')

    def test_set_is_supported(self) -> None:
        """SET is now supported — should parse successfully."""
        q = parse('MATCH (n {name: "X"}) SET n.name = "Y" RETURN n')
        assert q.set_clause is not None

    def test_merge_is_supported(self) -> None:
        """MERGE is now supported — should parse successfully."""
        q = parse('MERGE (n {name: "X"}) RETURN n')
        assert q.action == "merge"

    def test_unsupported_optional(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="OPTIONAL.*not supported"):
            parse('OPTIONAL MATCH (n {name: "X"}) RETURN n')

    def test_unsupported_unbounded_variable_length(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Unbounded"):
            parse('MATCH (n)-[:CHILD*]->(m) RETURN m')

    def test_invalid_syntax(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="Syntax error|Failed to parse"):
            parse("THIS IS NOT VALID")

    def test_missing_return(self) -> None:
        with pytest.raises(BrainQuerySyntaxError):
            parse('MATCH (n {name: "X"})')

    def test_unknown_rel_type(self) -> None:
        with pytest.raises(BrainQuerySyntaxError):
            parse('MATCH (n)-[:KNOWS]->(m) RETURN m')


# ---------------------------------------------------------------------------
# IR structure verification
# ---------------------------------------------------------------------------


class TestIRStructure:
    def test_brainquery_fields(self) -> None:
        q = parse('MATCH (n:Person {name: "X"}) WHERE n.name CONTAINS "Y" RETURN n.name, n.id')
        assert isinstance(q, BrainQuery)
        assert isinstance(q.nodes[0], NodePattern)
        assert isinstance(q.where_expr, WhereClause)
        assert isinstance(q.return_fields[0], ReturnField)

    def test_no_duplicate_nodes(self) -> None:
        """When a variable appears in both MATCH and CREATE, it should only be in nodes once."""
        q = parse('MATCH (p {name: "Parent"}) CREATE (p)-[:CHILD]->(c {name: "Child"})')
        var_names = [n.variable for n in q.nodes]
        assert var_names == ["p", "c"]  # p not duplicated


# ---------------------------------------------------------------------------
# SET clause parsing
# ---------------------------------------------------------------------------


class TestSetClause:
    def test_single_set_property(self) -> None:
        q = parse('MATCH (p {name: "X"}) SET p.label = "Architect" RETURN p')
        assert q.set_clause is not None
        assert len(q.set_clause.assignments) == 1
        a = q.set_clause.assignments[0]
        assert isinstance(a, PropertyAssignment)
        assert a.variable == "p"
        assert a.property == "label"
        assert a.value == "Architect"

    def test_multiple_set_properties(self) -> None:
        q = parse(
            'MATCH (p {name: "X"}) '
            'SET p.label = "Architect", p.foregroundColor = "#0000ff" '
            'RETURN p'
        )
        assert q.set_clause is not None
        assert len(q.set_clause.assignments) == 2
        assert q.set_clause.assignments[0].property == "label"
        assert q.set_clause.assignments[1].property == "foregroundColor"

    def test_set_null(self) -> None:
        q = parse('MATCH (p {name: "X"}) SET p.label = NULL RETURN p')
        assert q.set_clause is not None
        a = q.set_clause.assignments[0]
        assert isinstance(a, PropertyAssignment)
        assert a.value is None

    def test_set_type(self) -> None:
        q = parse('MATCH (p {name: "X"}) SET p:Person RETURN p')
        assert q.set_clause is not None
        a = q.set_clause.assignments[0]
        assert isinstance(a, TypeAssignment)
        assert a.variable == "p"
        assert a.type_name == "Person"

    def test_set_with_where(self) -> None:
        q = parse(
            'MATCH (p) WHERE p.name =~ "Lonnie" '
            'SET p.label = "Architect" RETURN p'
        )
        assert q.where_expr is not None
        assert q.set_clause is not None
        assert q.set_clause.assignments[0].value == "Architect"

    def test_set_name_property(self) -> None:
        q = parse('MATCH (p {name: "Old"}) SET p.name = "New" RETURN p')
        a = q.set_clause.assignments[0]
        assert a.property == "name"
        assert a.value == "New"

    def test_set_unsettable_property_rejected(self) -> None:
        with pytest.raises(Exception, match="not settable"):
            parse('MATCH (p {name: "X"}) SET p.id = "bad" RETURN p')

    def test_set_unknown_property_rejected(self) -> None:
        with pytest.raises(Exception, match="Unknown property"):
            parse('MATCH (p {name: "X"}) SET p.bogus = "bad" RETURN p')

    def test_no_set_clause(self) -> None:
        q = parse('MATCH (p {name: "X"}) RETURN p')
        assert q.set_clause is None

    def test_set_case_insensitive(self) -> None:
        q = parse('MATCH (p {name: "X"}) set p.Label = "test" RETURN p')
        assert q.set_clause is not None
        assert q.set_clause.assignments[0].property == "label"


# ---------------------------------------------------------------------------
# MERGE parsing
# ---------------------------------------------------------------------------


class TestMergeParsing:
    def test_basic_merge(self) -> None:
        q = parse('MERGE (p {name: "Test"}) RETURN p')
        assert q.action == "merge"
        assert q.nodes[0].properties["name"] == "Test"
        assert "p" in q.merge_variables

    def test_typed_merge(self) -> None:
        q = parse('MERGE (p:Person {name: "Alice"}) RETURN p')
        assert q.action == "merge"
        assert q.nodes[0].label == "Person"

    def test_merge_on_create_set(self) -> None:
        q = parse(
            'MERGE (p {name: "Test"}) '
            'ON CREATE SET p.label = "Created" RETURN p'
        )
        assert q.on_create_set is not None
        assert len(q.on_create_set.assignments) == 1
        assert q.on_create_set.assignments[0].value == "Created"

    def test_merge_on_match_set(self) -> None:
        q = parse(
            'MERGE (p {name: "Test"}) '
            'ON MATCH SET p.label = "Matched" RETURN p'
        )
        assert q.on_match_set is not None
        assert q.on_match_set.assignments[0].value == "Matched"

    def test_merge_both_on_clauses(self) -> None:
        q = parse(
            'MERGE (p {name: "Test"}) '
            'ON CREATE SET p.label = "New" '
            'ON MATCH SET p.label = "Existing" '
            'RETURN p'
        )
        assert q.on_create_set is not None
        assert q.on_match_set is not None
        assert q.on_create_set.assignments[0].value == "New"
        assert q.on_match_set.assignments[0].value == "Existing"

    def test_match_merge(self) -> None:
        q = parse(
            'MATCH (a {name: "Alice"}), (b {name: "Bob"}) '
            'MERGE (a)-[:JUMP]->(b)'
        )
        assert q.action == "match_merge"
        assert {"a", "b"} == q.match_variables
        assert len(q.relationships) == 1

    def test_match_merge_with_new_node(self) -> None:
        q = parse(
            'MATCH (parent {name: "Projects"}) '
            'MERGE (parent)-[:CHILD]->(c {name: "new-project"}) '
            'ON CREATE SET c.label = "Created" '
            'RETURN c'
        )
        assert q.action == "match_merge"
        assert "parent" in q.match_variables
        assert "c" in q.merge_variables

    def test_merge_no_return(self) -> None:
        q = parse('MERGE (p {name: "Test"})')
        assert q.action == "merge"
        assert q.return_fields == []


# ---------------------------------------------------------------------------
# DELETE parsing
# ---------------------------------------------------------------------------


class TestDeleteParsing:
    def test_basic_delete(self) -> None:
        q = parse('MATCH (n {name: "X"}) DELETE n')
        assert q.action == "match_delete"
        assert q.delete_clause is not None
        assert q.delete_clause.variables == ["n"]

    def test_delete_with_where(self) -> None:
        q = parse('MATCH (n) WHERE n.name = "X" DELETE n')
        assert q.action == "match_delete"
        assert q.where_expr is not None
        assert q.delete_clause.variables == ["n"]

    def test_detach_delete(self) -> None:
        q = parse('MATCH (n {name: "X"}) DETACH DELETE n')
        assert q.action == "match_delete"
        assert q.delete_clause.variables == ["n"]

    def test_delete_multiple_variables(self) -> None:
        q = parse('MATCH (a {name: "A"}), (b {name: "B"}) DELETE a, b')
        assert q.delete_clause.variables == ["a", "b"]

    def test_delete_relationship_variable(self) -> None:
        q = parse('MATCH (a {name: "A"})-[r:JUMP]->(b) DELETE r')
        assert q.action == "match_delete"
        assert q.delete_clause.variables == ["r"]
        assert "r" in q.rel_variables
        assert q.rel_variables["r"].rel_types == ["JUMP"]
        assert q.rel_variables["r"].source == "a"
        assert q.rel_variables["r"].target == "b"

    def test_named_rel_pattern(self) -> None:
        q = parse('MATCH (a {name: "A"})-[r:CHILD]->(b) DELETE r')
        assert q.relationships[0].variable == "r"
        assert q.relationships[0].rel_types == ["CHILD"]

    def test_unnamed_rel_pattern_no_variable(self) -> None:
        q = parse('MATCH (a {name: "A"})-[:CHILD]->(b) DELETE b')
        assert q.relationships[0].variable is None

    def test_delete_case_insensitive(self) -> None:
        q = parse('MATCH (n {name: "X"}) delete n')
        assert q.action == "match_delete"
        assert q.delete_clause.variables == ["n"]

    def test_detach_delete_case_insensitive(self) -> None:
        q = parse('MATCH (n {name: "X"}) detach delete n')
        assert q.action == "match_delete"

    def test_standalone_delete_rejected(self) -> None:
        with pytest.raises(BrainQuerySyntaxError):
            parse('DELETE (n {name: "X"})')


# ---------------------------------------------------------------------------
# Reserved keywords inside quoted strings
# ---------------------------------------------------------------------------


class TestKeywordsInStrings:
    """Keywords inside quoted strings must not trigger parser errors."""

    def test_union_in_name_property(self) -> None:
        q = parse('MATCH (t {name: "Task 16: Wildcard & Union Relations"}) RETURN t')
        assert q.nodes[0].properties["name"] == "Task 16: Wildcard & Union Relations"

    def test_multiple_keywords_in_name(self) -> None:
        q = parse('MATCH (t {name: "Match Delete Set Return"}) RETURN t')
        assert q.nodes[0].properties["name"] == "Match Delete Set Return"

    def test_keyword_in_where_equals(self) -> None:
        q = parse('MATCH (t) WHERE t.name = "Delete Old Archives" RETURN t')
        assert q.where_expr.value == "Delete Old Archives"

    def test_keyword_in_where_contains(self) -> None:
        q = parse('MATCH (t) WHERE t.name CONTAINS "Union" RETURN t')
        assert q.where_expr.value == "Union"

    def test_keyword_in_set_value(self) -> None:
        q = parse('MATCH (t) WHERE t.name CONTAINS "X" SET t.label = "Not Started" RETURN t')
        assert q.set_clause.assignments[0].value == "Not Started"

    def test_optional_in_string(self) -> None:
        q = parse('MATCH (t {name: "Optional Meeting Notes"}) RETURN t')
        assert q.nodes[0].properties["name"] == "Optional Meeting Notes"

    def test_with_in_string_not_preceded_by_starts_ends(self) -> None:
        q = parse('MATCH (t {name: "Work With Teams"}) RETURN t')
        assert q.nodes[0].properties["name"] == "Work With Teams"

    def test_collect_in_string(self) -> None:
        q = parse('MATCH (t {name: "Collect Feedback"}) RETURN t')
        assert q.nodes[0].properties["name"] == "Collect Feedback"

    def test_keywords_outside_strings_still_rejected(self) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="UNION"):
            parse("MATCH (a) RETURN a UNION MATCH (b) RETURN b")

    def test_keyword_regression_delete_still_works(self) -> None:
        q = parse('MATCH (a {name: "Alice"}), (b {name: "Bob"}) DELETE a')
        assert q.action == "match_delete"


# ---------------------------------------------------------------------------
# Arrows, ids, and the clause a relationship belongs to
# ---------------------------------------------------------------------------

ID = "9e115e02-fedb-4254-a1ae-39cce16c63e6"


class TestArrows:
    @pytest.mark.parametrize(("arrow", "direction", "types", "variable"), [
        ("-->", "out", None, None),
        ("-[:CHILD]->", "out", ["CHILD"], None),
        ("<-[:CHILD]-", "in", ["CHILD"], None),
        ("<-[]-", "in", None, None),
        ("-[r]-", "both", None, "r"),
        ("-[]-", "both", None, None),
        ("-[r:JUMP|SIBLING]-", "both", ["JUMP", "SIBLING"], "r"),
    ])
    def test_direction(self, arrow, direction, types, variable) -> None:
        rel = parse(f'MATCH (a {{name: "A"}}){arrow}(b) RETURN b').relationships[0]
        assert (rel.direction, rel.rel_types, rel.variable) == (direction, types, variable)
        assert (rel.source, rel.target, rel.phase) == ("a", "b", "match")

    def test_left_arrow_with_hops(self) -> None:
        rel = parse('MATCH (a {name: "A"})<-[:CHILD*1..3]-(b) RETURN b').relationships[0]
        assert (rel.direction, rel.min_hops, rel.max_hops) == ("in", 1, 3)

    def test_each_relationship_knows_its_clause(self) -> None:
        q = parse('MATCH (a {name: "A"})-->(b) CREATE (b)-[:JUMP]->(c {name: "C"})')
        assert [r.phase for r in q.relationships] == ["match", "create"]
        q = parse('MATCH (a {name: "A"})-->(b) MERGE (b)-[:JUMP]->(c {name: "C"})')
        assert [r.phase for r in q.relationships] == ["match", "merge"]

    def test_a_match_create_may_read_with_a_wildcard(self) -> None:
        q = parse('MATCH (a {name: "A"})-->(b) CREATE (b)-[:JUMP]->(c {name: "C"})')
        assert q.relationships[0].rel_types is None

    @pytest.mark.parametrize("query", [
        'MATCH (a {name: "A"}) CREATE (a)<-[:CHILD]-(b {name: "B"})',
        'MATCH (a {name: "A"}) CREATE (a)-[:CHILD]-(b {name: "B"})',
        'MATCH (a {name: "A"}) MERGE (a)<-[:CHILD]-(b {name: "B"})',
        'MATCH (a {name: "A"})<-[r:CHILD]-(b) DELETE r',
        'MATCH (a {name: "A"})-[r:CHILD]-(b) DELETE r',
    ])
    def test_a_write_needs_a_forward_arrow(self, query) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="needs a forward arrow"):
            parse(query)

    def test_deleting_a_thought_reached_by_a_left_arrow_is_allowed(self) -> None:
        q = parse('MATCH (a {name: "A"})<-[:CHILD]-(b) DELETE b')
        assert q.relationships[0].direction == "in"


class TestMatchById:
    def test_inline_id(self) -> None:
        q = parse(f'MATCH (n {{id: "{ID}"}}) RETURN n')
        assert q.nodes[0].properties == {"id": ID}

    def test_inline_id_and_name(self) -> None:
        q = parse(f'MATCH (n {{id: "{ID}", name: "X"}}) RETURN n')
        assert q.nodes[0].properties == {"id": ID, "name": "X"}

    def test_where_id(self) -> None:
        q = parse(f'MATCH (n) WHERE n.id = "{ID}" RETURN n')
        assert q.where_expr == WhereClause(variable="n", field="id", operator="=", value=ID)

    def test_id_is_null_still_parses(self) -> None:
        q = parse('MATCH (n {name: "X"})-->(m) WHERE m.id IS NOT NULL RETURN m')
        assert q.where_expr == ExistenceCondition(variable="m", property="id", negated=True)

    @pytest.mark.parametrize("query", [
        f'CREATE (n {{id: "{ID}", name: "X"}})',
        f'MERGE (n {{id: "{ID}", name: "X"}})',
    ])
    def test_a_write_cannot_set_an_id(self, query) -> None:
        with pytest.raises(BrainQuerySyntaxError, match="cannot set an id"):
            parse(query)


class TestPlainLanguageErrors:
    @pytest.mark.parametrize(("query", "message"), [
        ("MATCH (n) RETURN count(n)", "'COUNT' is not supported"),
        ("MATCH (n) RETURN COUNT (n)", "'COUNT' is not supported"),
        ("MATCH (n) RETURN DISTINCT n", "'DISTINCT' is not supported in RETURN"),
        ("MATCH (n) RETURN n ORDER BY n.name", "'ORDER BY' is not supported in RETURN"),
        ("MATCH (n) RETURN n SKIP 5", "'SKIP' is not supported in RETURN"),
        ("MATCH (n) RETURN n LIMIT 5", "'LIMIT' is not supported in RETURN"),
        ("MATCH (n) RETURN n.name AS title", "'AS' is not supported in RETURN"),
        ('MATCH (n) WHERE n.name <> "X" RETURN n', "'<>' is not supported"),
        ('MATCH (n) WHERE n.name != "X" RETURN n', "'!=' is not supported"),
        ("MATCH (n) RETURN n.typeId", "RETURN n.typeId is not supported"),
        ("MATCH (n) RETURN n.label", "RETURN n.label is not supported"),
        ('MATCH (a {name: "A"})--(b) RETURN b', "'--' starts a comment"),
        ('MATCH (a {name: "A"})<--(b) RETURN b', "'--' starts a comment"),
    ])
    def test_unsupported_syntax_is_named(self, query, message) -> None:
        with pytest.raises(BrainQuerySyntaxError, match=message):
            parse(query)

    def test_keywords_inside_strings_and_comments_are_ignored(self) -> None:
        q = parse('MATCH (n {name: "Count AS Limit"}) RETURN n -- distinct, ordered')
        assert q.nodes[0].properties == {"name": "Count AS Limit"}

    def test_a_syntax_error_names_what_it_expected(self) -> None:
        with pytest.raises(BrainQuerySyntaxError) as info:
            parse('MATCH (n) WHERE n.name ~ "x" RETURN n')
        message = str(info.value)
        assert "line 1, column 24" in message
        assert "Expected one of: =, =~, CONTAINS, ENDS, IS, SIMILAR, STARTS" in message
        assert "__ANON" not in message and "EQUAL" not in message

    def test_a_query_that_stops_short_says_so(self) -> None:
        with pytest.raises(BrainQuerySyntaxError) as info:
            parse('MATCH (n {name: "X"})')
        message = str(info.value)
        assert message.startswith("Syntax error at the end of the query:")
        assert "a comma" in message and "RETURN" in message

    def test_a_validation_error_is_not_wrapped(self) -> None:
        with pytest.raises(BrainQuerySyntaxError) as info:
            parse('MATCH (p {name: "X"}) CREATE (p)-->(n {name: "Y"})')
        assert str(info.value).startswith("CREATE requires exactly one relation type")
