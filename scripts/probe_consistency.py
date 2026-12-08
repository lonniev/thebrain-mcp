"""Measure how long TheBrain's read paths take to show writes. SCRATCH BRAINS ONLY.

This creates, renames, links and deletes thoughts, so it refuses to run unless
the brain's name is exactly the one passed with ``--scratch-brain-name`` and the
brain is small (``--max-thoughts``). Do not point it at a brain the desktop app
syncs: the repo has seen desktop sync resurrect API deletes.

For each write it polls, from a second client that has written nothing (so
this server's session overlay can't hide the lag), until each read path shows
the change:

* ``by_id``: GET a thought or link by id (the command store)
* ``graph``: GET the parent's graph
* ``name_exact``: the nameExact index
* ``search``: names-only search
* ``change_log``: the brain's modifications

It also records what deleting a thought that is not there answers, and then
deletes everything it made. Usage::

    THEBRAIN_API_KEY=... uv run python scripts/probe_consistency.py \\
        --brain-id <uuid> --scratch-brain-name "<exact name>" [--rounds 3] [--markdown]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError, TheBrainNotFoundError
from thebrain_mcp.api.errors import TheBrainRateLimitedError
from thebrain_mcp.tools.stats import since_marker
from thebrain_mcp.utils.constants import ModificationType

Check = Callable[[], Awaitable[bool]]

# Every thought the probe makes starts with this, so strays are easy to find and sweep.
NAME_PREFIX = "zz-lag-probe-"


class ProbeRefusedError(Exception):
    """The brain is not the named scratch brain, so nothing was written."""


@dataclass
class Clock:
    """Where the probe reads the time and waits; tests pass the fake's."""

    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    interval: float = 0.5
    timeout: float = 30.0


@dataclass
class Results:
    """Seconds until each read path showed each write (None: not within the timeout)."""

    api_version: str = ""
    lags: dict[str, dict[str, list[float | None]]] = field(default_factory=dict)
    delete_missing: dict[str, Any] = field(default_factory=dict)
    cleanup_failures: list[str] = field(default_factory=list)

    def add(self, write: str, seen: dict[str, float | None]) -> None:
        for path, lag in seen.items():
            self.lags.setdefault(write, {}).setdefault(path, []).append(lag)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for write, paths in self.lags.items():
            for path, lags in paths.items():
                seen = [lag for lag in lags if lag is not None]
                out.setdefault(write, {})[path] = {
                    "n": len(lags),
                    "missed": len(lags) - len(seen),
                    "min": min(seen) if seen else None,
                    "median": statistics.median(seen) if seen else None,
                    "max": max(seen) if seen else None,
                }
        return {
            "api_version": self.api_version,
            "lag_seconds": out,
            "delete_missing_thought": self.delete_missing,
            "cleanup_failures": self.cleanup_failures,
        }

    def markdown(self) -> str:
        rows = ["| write | read path | n | missed | min s | median s | max s |",
                "|---|---|---|---|---|---|---|"]
        for write, paths in self.summary()["lag_seconds"].items():
            for path, s in paths.items():
                cells = [_fmt(s[k]) for k in ("min", "median", "max")]
                rows.append(f"| {write} | {path} | {s['n']} | {s['missed']} | " + " | ".join(cells) + " |")
        rows.append("")
        rows.append(f"Deleting a missing thought answered: {json.dumps(self.delete_missing)}")
        if self.cleanup_failures:
            rows.append(f"CLEANUP FAILED, delete by hand: {json.dumps(self.cleanup_failures)}")
        return "\n".join(rows)


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


async def watch(checks: dict[str, Check], clock: Clock) -> dict[str, float | None]:
    """Poll every check each tick; record when each first holds.

    A check that raises a TheBrainAPIError counts as "not yet".
    """
    start = clock.now()
    seen: dict[str, float | None] = dict.fromkeys(checks)
    while True:
        for path, check in checks.items():
            if seen[path] is not None:
                continue
            try:
                if await check():
                    seen[path] = clock.now() - start
            except TheBrainAPIError:
                pass
        if all(lag is not None for lag in seen.values()) or clock.now() - start >= clock.timeout:
            return seen
        await clock.sleep(clock.interval)


async def _exists(read: Callable[[], Awaitable[Any]]) -> bool:
    try:
        await read()
    except TheBrainNotFoundError:
        return False
    return True


async def _logged(reader: TheBrainAPI, brain_id: str, since: str, mod_type: int, source_id: str) -> bool:
    mods = await reader.get_brain_modifications(brain_id, max_logs=100, start_time=since)
    return any(m.mod_type == mod_type and m.source_id == source_id for m in mods)


async def _named(reader: TheBrainAPI, brain_id: str, name: str, thought_id: str) -> bool:
    return any(t.id == thought_id for t in await reader.get_thoughts_by_name(brain_id, name))


async def _searched(reader: TheBrainAPI, brain_id: str, name: str, thought_id: str) -> bool:
    results = await reader.search_thoughts(brain_id, name, only_search_thought_names=True)
    return any(r.source_thought and r.source_thought.id == thought_id for r in results)


async def _in_graph(
    reader: TheBrainAPI, brain_id: str, parent_id: str, attr: str, thought_id: str, name: str | None
) -> bool:
    graph = await reader.get_thought_graph(brain_id, parent_id)
    return any(t.id == thought_id and (name is None or t.name == name)
               for t in getattr(graph, attr) or [])


async def guard(reader: TheBrainAPI, brain_id: str, scratch_name: str, max_thoughts: int) -> None:
    """Refuse unless *brain_id* is the named, small scratch brain."""
    brain = await reader.get_brain(brain_id)
    if brain.name != scratch_name:
        raise ProbeRefusedError(f"Brain {brain_id} is named {brain.name!r}, not {scratch_name!r}.")
    stats = await reader.get_brain_stats(brain_id)
    if stats.thoughts is None or stats.thoughts > max_thoughts:
        raise ProbeRefusedError(
            f"Brain {brain_id} has {stats.thoughts} thoughts (limit {max_thoughts}); "
            "that is not a scratch brain."
        )


async def probe(
    writer: TheBrainAPI,
    reader: TheBrainAPI,
    brain_id: str,
    scratch_name: str,
    *,
    rounds: int = 3,
    max_thoughts: int = 200,
    clock: Clock | None = None,
) -> Results:
    """Run the probe. *writer* writes; *reader* (which writes nothing) observes."""
    clock = clock or Clock()
    await guard(reader, brain_id, scratch_name, max_thoughts)
    results = Results(api_version=writer.api_version)
    tag = uuid.uuid4().hex[:8]
    made: list[str] = []
    try:
        root = (await writer.create_thought(
            brain_id, {"name": f"{NAME_PREFIX}{tag}", "kind": 1, "acType": 0}
        ))["id"]
        made.append(root)
        for n in range(rounds):
            await _round(writer, reader, brain_id, root, f"{NAME_PREFIX}{tag}-{n}", made, results, clock)
        results.delete_missing = await _delete_missing(writer, brain_id, clock)
    finally:
        for thought_id in reversed(made):
            await _clean_up(writer, brain_id, thought_id, results, clock)
    return results


async def _round(
    writer: TheBrainAPI, reader: TheBrainAPI, brain_id: str, root: str, name: str,
    made: list[str], results: Results, clock: Clock,
) -> None:
    since = since_marker()
    tid = (await writer.create_thought(brain_id, {
        "name": name, "kind": 1, "acType": 0, "sourceThoughtId": root, "relation": 1,
    }))["id"]
    made.append(tid)
    results.add("create", await watch({
        "by_id": lambda: _exists(lambda: reader.get_thought(brain_id, tid)),
        "graph": lambda: _in_graph(reader, brain_id, root, "children", tid, None),
        "name_exact": lambda: _named(reader, brain_id, name, tid),
        "search": lambda: _searched(reader, brain_id, name, tid),
        "change_log": lambda: _logged(reader, brain_id, since, ModificationType.CREATED, tid),
    }, clock))

    renamed = f"{name} renamed"
    since = since_marker()
    await writer.update_thought(brain_id, tid, {"name": renamed})

    async def by_id_renamed() -> bool:
        return (await reader.get_thought(brain_id, tid)).name == renamed

    async def old_name_gone() -> bool:
        return not await _named(reader, brain_id, name, tid)

    results.add("rename", await watch({
        "by_id": by_id_renamed,
        "graph": lambda: _in_graph(reader, brain_id, root, "children", tid, renamed),
        "name_exact": lambda: _named(reader, brain_id, renamed, tid),
        "name_exact_old_gone": old_name_gone,
        "search": lambda: _searched(reader, brain_id, renamed, tid),
        "change_log": lambda: _logged(reader, brain_id, since, ModificationType.CHANGED_NAME, tid),
    }, clock))

    other = (await writer.create_thought(brain_id, {
        "name": f"{name} jump", "kind": 1, "acType": 0, "sourceThoughtId": root, "relation": 1,
    }))["id"]
    made.append(other)
    lid = (await writer.create_link(
        brain_id, {"thoughtIdA": tid, "thoughtIdB": other, "relation": 3}
    ))["id"]
    results.add("link", await watch({
        "by_id": lambda: _exists(lambda: reader.get_link(brain_id, lid)),
        "by_pair": lambda: _link_between(reader, brain_id, tid, other),
        "graph": lambda: _in_graph(reader, brain_id, tid, "jumps", other, None),
    }, clock))
    await writer.delete_link(brain_id, lid)

    async def link_gone() -> bool:
        return not await _exists(lambda: reader.get_link(brain_id, lid))

    async def jump_gone() -> bool:
        return not await _in_graph(reader, brain_id, tid, "jumps", other, None)

    results.add("unlink", await watch({"by_id": link_gone, "graph": jump_gone}, clock))

    since = since_marker()
    await writer.delete_thought(brain_id, tid)
    made.remove(tid)

    async def gone(check: Check) -> bool:
        return not await check()

    results.add("delete", await watch({
        "by_id": lambda: gone(lambda: _exists(lambda: reader.get_thought(brain_id, tid))),
        "graph": lambda: gone(lambda: _in_graph(reader, brain_id, root, "children", tid, None)),
        "name_exact": lambda: gone(lambda: _named(reader, brain_id, renamed, tid)),
        "search": lambda: gone(lambda: _searched(reader, brain_id, renamed, tid)),
        "change_log": lambda: _logged(reader, brain_id, since, ModificationType.DELETED, tid),
    }, clock))


async def _link_between(reader: TheBrainAPI, brain_id: str, a: str, b: str) -> bool:
    return await reader.get_link_between(brain_id, a, b) is not None


RATE_LIMIT_PAUSES = 5
RATE_LIMIT_PAUSE_SECONDS = 5.0


async def _delete_missing(
    writer: TheBrainAPI, brain_id: str, clock: Clock
) -> dict[str, Any]:
    """What TheBrain answers, raw and unretried, to deleting a thought that isn't there.

    A 429 says nothing about it, so the probe waits and asks again."""
    for _ in range(RATE_LIMIT_PAUSES):
        response = await writer.client.request(
            "DELETE", writer.path(f"/thoughts/{brain_id}/{uuid.uuid4()}")
        )
        if response.status_code != 429:
            break
        await clock.sleep(RATE_LIMIT_PAUSE_SECONDS)
    return {"status": response.status_code, "body": response.text[:300]}


async def _clean_up(
    writer: TheBrainAPI, brain_id: str, thought_id: str, results: Results, clock: Clock
) -> None:
    """Delete a thought the probe made, outwaiting rate limits so nothing is left behind."""
    for attempt in range(RATE_LIMIT_PAUSES):
        try:
            await writer.delete_thought(brain_id, thought_id)
        except TheBrainNotFoundError:
            return
        except TheBrainRateLimitedError:
            if attempt < RATE_LIMIT_PAUSES - 1:
                await clock.sleep(RATE_LIMIT_PAUSE_SECONDS)
                continue
            results.cleanup_failures.append(f"{thought_id}: rate limited")
        except TheBrainAPIError as e:
            results.cleanup_failures.append(f"{thought_id}: {e}")
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--brain-id", required=True)
    parser.add_argument("--scratch-brain-name", required=True,
                        help="the brain's exact name; the probe refuses any other brain")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-thoughts", type=int, default=200)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--interval", type=float, default=0.5,
                        help="seconds between polls (raise it if TheBrain answers 429)")
    parser.add_argument("--api-version", choices=("v1", "v2"), default="v2")
    parser.add_argument("--markdown", action="store_true", help="print a table for the docs")
    args = parser.parse_args(argv)
    api_key = os.environ.get("THEBRAIN_API_KEY")
    if not api_key:
        parser.error("set THEBRAIN_API_KEY")

    async def run() -> Results:
        def client() -> TheBrainAPI:
            return TheBrainAPI(api_key, api_version=args.api_version)

        async with client() as writer, client() as reader:
            return await probe(
                writer, reader, args.brain_id, args.scratch_brain_name,
                rounds=args.rounds, max_thoughts=args.max_thoughts,
                clock=Clock(timeout=args.timeout, interval=args.interval),
            )

    try:
        results = asyncio.run(run())
    except ProbeRefusedError as e:
        print(f"Refused: {e}", file=sys.stderr)
        return 2
    print(results.markdown() if args.markdown else json.dumps(results.summary(), indent=2))
    return 1 if results.cleanup_failures else 0


if __name__ == "__main__":
    sys.exit(main())
