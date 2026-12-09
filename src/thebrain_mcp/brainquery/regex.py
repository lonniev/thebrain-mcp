"""Regular expressions over thought names, for BrainQuery's ``=~`` operator.

``n.name =~ "pattern"`` is a Python regular expression that must match the whole
name (Cypher semantics: ``re.fullmatch``). It is case-sensitive; start the
pattern with ``(?i)`` for a case-insensitive match.

TheBrain has no regex index, so a top-level ``=~`` needs literal text to search
for: :func:`compile_name_regex` finds the literal run every match must contain
(one per alternative of a top-level ``a|b``) and the planner searches thought
names for it before applying the pattern.

Patterns come from callers, so they are guarded twice:

* Before compiling, a pattern longer than :data:`MAX_PATTERN_LENGTH` is refused,
  and so are the constructs behind catastrophic backtracking: a quantifier
  nested inside another (``(a+)+``), backreferences and lookarounds.
* Python's ``re`` cannot be interrupted, so :func:`fullmatch_names` runs the
  match in a child interpreter and kills it after :data:`REGEX_TIMEOUT_SECONDS`.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import dataclass

# re's own parser: the same tree re.compile builds, so the guard sees exactly
# what would run. Private, but stable across the Python versions we support (3.12+).
from re import _constants as sre
from re import _parser as sre_parse

MAX_PATTERN_LENGTH = 200
REGEX_TIMEOUT_SECONDS = 1.0
# Shorter literals would search for nearly every thought.
MIN_LITERAL_LENGTH = 2

_REPEATS = (sre.MAX_REPEAT, sre.MIN_REPEAT, sre.POSSESSIVE_REPEAT)

# Runs in a fresh, isolated interpreter (-I -S): reads {"pattern", "names"},
# writes one boolean per name.
_WORKER = (
    "import json, re, sys\n"
    "job = json.load(sys.stdin)\n"
    "rx = re.compile(job['pattern'])\n"
    "json.dump([rx.fullmatch(n) is not None for n in job['names']], sys.stdout)\n"
)


class RegexError(ValueError):
    """A ``=~`` pattern that is malformed, unsafe, or ran too long."""


@dataclass(frozen=True)
class NameRegex:
    """A validated ``=~`` pattern."""

    pattern: str
    # The literal each match must contain, one per top-level alternative;
    # empty when some alternative has no literal of MIN_LITERAL_LENGTH.
    search_terms: tuple[str, ...]


def compile_name_regex(pattern: str) -> NameRegex:
    """Validate *pattern* for ``=~``; raise :class:`RegexError` saying why not."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise RegexError(
            f"Regex is {len(pattern)} characters; the limit is {MAX_PATTERN_LENGTH}."
        )
    try:
        tree = sre_parse.parse(pattern)
    except re.error as e:
        raise RegexError(f"Invalid regex {pattern!r}: {e}.") from e
    _refuse_unsafe(tree, inside_repeat=False)
    return NameRegex(pattern=pattern, search_terms=_search_terms(tree))


async def fullmatch_names(regex: NameRegex, names: list[str]) -> list[bool]:
    """Which of *names* the pattern fully matches, under a hard time limit."""
    if not names:
        return []
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", "-c", _WORKER,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    job = json.dumps({"pattern": regex.pattern, "names": names}).encode()
    try:
        out, err = await asyncio.wait_for(proc.communicate(job), REGEX_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RegexError(
            f"Regex {regex.pattern!r} took longer than {REGEX_TIMEOUT_SECONDS:g} s and "
            f"was stopped. Simplify it: fewer '.*' runs, more literal text."
        ) from None
    if proc.returncode != 0:
        raise RuntimeError(f"Regex worker failed: {err.decode(errors='replace').strip()}")
    return json.loads(out)


def _refuse_unsafe(tree: sre_parse.SubPattern, *, inside_repeat: bool) -> None:
    for op, av in tree:
        if op in (sre.GROUPREF, sre.GROUPREF_EXISTS):
            raise RegexError("Backreferences are not supported in =~ patterns.")
        if op in (sre.ASSERT, sre.ASSERT_NOT):
            raise RegexError(
                "Lookahead and lookbehind are not supported in =~ patterns."
            )
        if op in _REPEATS:
            _, high, body = av
            repeats = high > 1
            if repeats and inside_repeat:
                raise RegexError(
                    "Nested quantifiers like (a+)+ are not supported in =~ patterns: "
                    "they can take exponential time. Quantify the inner part only."
                )
            _refuse_unsafe(body, inside_repeat=inside_repeat or repeats)
        elif op == sre.SUBPATTERN:
            _refuse_unsafe(av[-1], inside_repeat=inside_repeat)
        elif op == sre.ATOMIC_GROUP:
            _refuse_unsafe(av, inside_repeat=inside_repeat)
        elif op == sre.BRANCH:
            for alternative in av[1]:
                _refuse_unsafe(alternative, inside_repeat=inside_repeat)


def _alternatives(tree: sre_parse.SubPattern) -> list[sre_parse.SubPattern]:
    """The top-level alternatives of ``a|b`` (also inside one bare group)."""
    if len(tree) == 1:
        op, av = tree[0]
        if op == sre.BRANCH:
            return list(av[1])
        if op == sre.SUBPATTERN:
            return _alternatives(av[-1])
    return [tree]


def _longest_literal(tree: sre_parse.SubPattern) -> str:
    """The longest run of literal characters every match of *tree* contains."""
    best = ""
    run: list[str] = []

    def consider(candidate: str) -> None:
        nonlocal best
        if len(candidate) > len(best):
            best = candidate

    for op, av in tree:
        if op == sre.LITERAL:
            run.append(chr(av))
            continue
        consider("".join(run))
        run = []
        if op == sre.SUBPATTERN and len(_alternatives(av[-1])) == 1:
            consider(_longest_literal(av[-1]))
        elif op in _REPEATS and av[0] >= 1 and len(_alternatives(av[2])) == 1:
            consider(_longest_literal(av[2]))
    consider("".join(run))
    return best


def _search_terms(tree: sre_parse.SubPattern) -> tuple[str, ...]:
    terms = tuple(_longest_literal(alt).strip() for alt in _alternatives(tree))
    if any(len(term) < MIN_LITERAL_LENGTH for term in terms):
        return ()
    return terms
