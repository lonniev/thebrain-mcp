"""Regular expressions over thought names, for BrainQuery's ``=~`` operator.

``n.name =~ "pattern"`` is a Python regular expression, with all of ``re``'s
syntax, that must match the whole name (Cypher semantics: ``re.fullmatch``). It
is case-sensitive; start the pattern with ``(?i)`` for a case-insensitive match.

TheBrain cannot list thoughts, so a regex never finds anything: the planner
fetches the names of a region the query scopes it to (what a traversal from a
``{name}`` or ``{id}`` thought reaches) and filters them here.

The only protection against a runaway pattern is a clock. Python's ``re`` cannot
be interrupted, so :func:`fullmatch_names` runs the match in a child interpreter
and kills it after :data:`REGEX_TIMEOUT_SECONDS`.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys

REGEX_TIMEOUT_SECONDS = 1.0
# Not a limit on syntax: a pattern is compiled in this process to report mistakes
# at parse time, and compiling costs about 1.4 µs per character (2 MB: 3 s with
# the event loop blocked). This bounds that to about 15 ms.
MAX_PATTERN_LENGTH = 10_000

# Runs in a fresh, isolated interpreter (-I -S): reads {"pattern", "names"},
# writes one boolean per name.
_WORKER = (
    "import json, re, sys\n"
    "job = json.load(sys.stdin)\n"
    "rx = re.compile(job['pattern'])\n"
    "json.dump([rx.fullmatch(n) is not None for n in job['names']], sys.stdout)\n"
)

_FLAG_GROUP = re.compile(r"\(\?[aiLmsux]+\)")


class RegexError(ValueError):
    """A ``=~`` pattern that is malformed, too long, or ran too long."""


def check_name_regex(pattern: str) -> None:
    """Raise :class:`RegexError` saying why *pattern* is not a usable regex."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise RegexError(
            f"Regex is {len(pattern)} characters; the limit is {MAX_PATTERN_LENGTH}."
        )
    try:
        re.compile(pattern)
    except re.error as e:
        raise RegexError(_describe_re_error(pattern, e)) from e
    except RecursionError:
        raise RegexError("Regex is nested too deeply to compile.") from None
    except OverflowError:
        raise RegexError(
            f"Regex {_shown(pattern)} has a repetition count that is too large."
        ) from None


def _shown(pattern: str) -> str:
    return repr(pattern if len(pattern) <= 80 else f"{pattern[:80]}…")


def _describe_re_error(pattern: str, error: re.error) -> str:
    if "global flags not at the start" in str(error) and _FLAG_GROUP.search(pattern):
        flags = "".join(group[2:-1] for group in _FLAG_GROUP.findall(pattern))
        fixed = f"(?{flags}){_FLAG_GROUP.sub('', pattern)}"
        return (
            f"Put (?{flags}) at the start of the pattern: use \"{fixed}\" "
            f"instead of \"{pattern}\"."
        )
    return f"Invalid regex {_shown(pattern)}: {error}."


async def fullmatch_names(pattern: str, names: list[str]) -> list[bool]:
    """Which of *names* the pattern fully matches, under a hard time limit."""
    if not names:
        return []
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", "-c", _WORKER,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    job = json.dumps({"pattern": pattern, "names": names}).encode()
    try:
        out, err = await asyncio.wait_for(proc.communicate(job), REGEX_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RegexError(
            f"Regex {_shown(pattern)} took longer than {REGEX_TIMEOUT_SECONDS:g} s and "
            f"was stopped. Simplify it: fewer '.*' runs, more literal text."
        ) from None
    if proc.returncode != 0:
        raise RuntimeError(f"Regex worker failed: {err.decode(errors='replace').strip()}")
    return json.loads(out)
