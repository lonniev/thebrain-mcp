"""Regular expressions over thought names, for BrainQuery's ``=~`` operator.

``n.name =~ "pattern"`` is a Python regular expression that must match the whole
name (Cypher semantics: ``re.fullmatch``). It is case-sensitive; start the
pattern with ``(?i)`` for a case-insensitive match.

TheBrain has no regex index, so a top-level ``=~`` needs literal text to search
for. Its search finds whole words and word beginnings, never a fragment from the
middle of a word, so :func:`compile_name_regex` looks for the literal words every
match must contain *where a word starts* (one set per alternative of a top-level
``a|b``) and the planner searches thought names for them before applying the
pattern. A pattern with none is a full scan, which the planner refuses.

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
# One name search per term: a class or alternation is expanded into search words
# only while the whole pattern needs no more searches than this.
MAX_SEARCH_TERMS = 8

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
    # Words to search for, case-insensitively distinct, every match containing
    # one starting at a word start (each top-level alternative contributes at
    # least one). Empty when some alternative has no such literal of
    # MIN_LITERAL_LENGTH, or the pattern would need more than MAX_SEARCH_TERMS.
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
        raise RegexError(_describe_re_error(pattern, e)) from e
    _refuse_unsafe(tree, inside_repeat=False)
    return NameRegex(pattern=pattern, search_terms=_search_terms(tree))


_FLAG_GROUP = re.compile(r"\(\?[aiLmsux]+\)")


def _describe_re_error(pattern: str, error: re.error) -> str:
    if "global flags not at the start" in str(error) and _FLAG_GROUP.search(pattern):
        flags = "".join(group[2:-1] for group in _FLAG_GROUP.findall(pattern))
        fixed = f"(?{flags}){_FLAG_GROUP.sub('', pattern)}"
        return (
            f"Put (?{flags}) at the start of the pattern: use \"{fixed}\" "
            f"instead of \"{pattern}\"."
        )
    return f"Invalid regex {pattern!r}: {error}."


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


@dataclass
class _Run:
    """A stretch of the pattern that is literal text; each variant is one spelling."""

    variants: list[str]
    at_word_start: bool

    def terms(self) -> tuple[str, ...]:
        """The words to search for, or () when this run gives no usable word.

        A run that begins mid-word only offers the words after its first space.
        """
        words = [
            (v if self.at_word_start else v.partition(" ")[2]).strip()
            for v in self.variants
        ]
        if any(len(word) < MIN_LITERAL_LENGTH for word in words):
            return ()
        return _distinct(words)


def _distinct(texts: list[str]) -> tuple[str, ...]:
    """*texts* without case-only repeats, in first-seen order."""
    unique: dict[str, str] = {}
    for text in texts:
        unique.setdefault(text.casefold(), text)
    return tuple(unique.values())


def _combine(left: list[str], right: list[str]) -> list[str] | None:
    """Every spelling of *left* followed by *right*; None past MAX_SEARCH_TERMS."""
    merged = _distinct([a + b for a in left for b in right])
    return list(merged) if len(merged) <= MAX_SEARCH_TERMS else None


def _class_chars(members: list) -> list[str] | None:
    """The characters of a small ``[...]`` class; None for a negated, wide or category one."""
    chars: list[str] = []
    for kind, value in members:
        if kind == sre.LITERAL:
            chars.append(chr(value))
        elif kind == sre.RANGE and value[1] - value[0] < MAX_SEARCH_TERMS:
            chars.extend(chr(c) for c in range(value[0], value[1] + 1))
        else:
            return None
    return chars


def _sequence_variants(tree: sre_parse.SubPattern) -> list[str] | None:
    """Every spelling of a pattern made only of literals, small classes and alternations."""
    variants = [""]
    for op, av in tree:
        item = _item_variants(op, av, expand=True)
        combined = None if item is None else _combine(variants, item)
        if combined is None:
            return None
        variants = combined
    return variants


def _item_variants(op, av, *, expand: bool) -> list[str] | None:
    """The spellings of one pattern item, or None when it is not plain text.

    Without *expand* only a literal character is plain text; with it, so are a
    small class (``[Ww]``) and a group or alternation of plain text.
    """
    if op == sre.LITERAL:
        return [chr(av)]
    if not expand:
        return None
    if op == sre.IN:
        return _class_chars(av)
    if op == sre.SUBPATTERN:
        return _sequence_variants(av[-1])
    if op == sre.BRANCH:
        spellings: list[str] = []
        for alternative in av[1]:
            variants = _sequence_variants(alternative)
            if variants is None:
                return None
            spellings += variants
        return spellings if len(_distinct(spellings)) <= MAX_SEARCH_TERMS else None
    return None


def _is_space(av) -> bool:
    return av == [(sre.CATEGORY, sre.CATEGORY_SPACE)]


def _opens_word(op, av) -> bool:
    """Whether what follows this item starts a word: ``^``, ``\\b``, ``\\s``, ``.*``."""
    if op == sre.AT:
        return av in (sre.AT_BEGINNING, sre.AT_BEGINNING_STRING, sre.AT_BOUNDARY)
    if op == sre.IN:
        return _is_space(av)
    if op in _REPEATS:
        low, high, body = av
        if len(body) != 1:
            return False
        (body_op, body_av), = body
        if body_op == sre.ANY:
            return low == 0 and high == sre.MAXREPEAT
        return low >= 1 and body_op == sre.IN and _is_space(body_av)
    return False


def _runs(tree: sre_parse.SubPattern, word_start: bool, *, expand: bool) -> list[_Run]:
    """The literal runs every match of *tree* contains, each with where it starts.

    *word_start* says whether the first item starts a word. A single-alternative
    group, or a repeat that runs at least once, is searched inside.
    """
    runs: list[_Run] = []
    current: _Run | None = None
    for op, av in tree:
        item = _item_variants(op, av, expand=expand)
        grown = None if item is None else _combine(
            current.variants if current else [""], item
        )
        if grown is not None:
            if current is None:
                current = _Run(grown, word_start)
            else:
                current.variants = grown
            continue
        if current:
            runs.append(current)
            current = None
        if op == sre.SUBPATTERN and len(_alternatives(av[-1])) == 1:
            runs += _runs(av[-1], word_start, expand=expand)
        elif op in _REPEATS and av[0] >= 1 and len(_alternatives(av[2])) == 1:
            runs += _runs(av[2], word_start, expand=expand)
        word_start = _opens_word(op, av)
    if current:
        runs.append(current)
    return runs


def _alternative_terms(tree: sre_parse.SubPattern) -> tuple[str, ...]:
    """The best words to search for one alternative; () when it has none.

    Plain literals are tried first, so ``(John|Mary) Walsh`` searches "Walsh"
    once; only when they give nothing are classes and alternations expanded
    (``[Ww]alsh`` searches "Walsh").
    """
    for expand in (False, True):
        usable = [t for run in _runs(tree, True, expand=expand) if (t := run.terms())]
        if usable:
            return max(usable, key=lambda t: (min(map(len, t)), -len(t)))
    return ()


def _search_terms(tree: sre_parse.SubPattern) -> tuple[str, ...]:
    terms: list[str] = []
    for alternative in _alternatives(tree):
        alternative_terms = _alternative_terms(alternative)
        if not alternative_terms:
            return ()
        terms += alternative_terms
    unique = _distinct(terms)
    return unique if len(unique) <= MAX_SEARCH_TERMS else ()
