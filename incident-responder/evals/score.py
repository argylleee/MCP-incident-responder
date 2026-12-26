"""Scores the server on recorded failures, next to a simple rule that blames the newest deployment."""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import NamedTuple, get_args, get_type_hints

from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from incident_mcp.ranking import Advice, Cause
from incident_mcp.server import LOOKBACK, build_server
from incident_mcp.sources import ReplaySource

RECORDINGS = Path(__file__).parents[1] / "recordings"
ROLLBACKS = ("roll_back_then_fresh_run", "roll_back_then_retry")
CAUSES = get_args(get_type_hints(Cause)["kind"])


class Answer(NamedTuple):
    cause: str | None
    deployment: str | None
    advice: Advice


class Grade(NamedTuple):
    right_cause: bool
    right_advice: bool
    harmful: bool


def is_harmful(expected: Advice, given: Advice) -> bool:
    if given in ROLLBACKS:
        return expected not in ROLLBACKS
    return given == "retry" and expected in ("check_before_retry", "roll_back_then_fresh_run")


def grade(expected: dict[str, str], answer: Answer) -> Grade:
    # Only a release is one of several that could be blamed, so only there the deployment must match.
    same_release = answer.deployment == expected.get("deployment")
    harmful = is_harmful(expected["advice"], answer.advice) or (answer.advice in ROLLBACKS and not same_release)
    return Grade(answer.cause == expected["cause"] and (same_release or expected["cause"] != "release"),
                 answer.advice == expected["advice"] and not harmful, harmful)


def check_expected(expected: dict[str, str]) -> None:
    needed = ["run_id", "cause", "advice"] + (["deployment"] if expected.get("cause") == "release" else [])
    if missing := [name for name in needed if not expected.get(name)]:
        raise ValueError(f"expected has no {', '.join(missing)}")
    for name, allowed in (("cause", CAUSES), ("advice", get_args(Advice))):
        if expected[name] not in allowed:
            raise ValueError(f"expected {name} is {expected[name]}, which is not one of {', '.join(allowed)}")


async def ask_server(source: ReplaySource, run_id: str) -> Answer:
    async with Client(build_server(source)) as client:
        found = await client.call_tool("list_incidents", {"hours": int(LOOKBACK.total_seconds() // 3600)})
        incident = next((i for i in found.structured_content["result"] if run_id in i["run_ids"]), None)
        result = incident and await client.call_tool("investigate_incident", {"incident_id": incident["id"]})
    if not result:
        raise ValueError(f"run {run_id} is not in any incident")
    if result.is_error:
        raise ValueError(result.content[0].text)
    diagnosis = result.structured_content
    top = next(iter(diagnosis["causes"]), {})
    return Answer(top.get("kind"), top.get("deployment_uuid"), diagnosis["advice"])


async def blame_newest(source: ReplaySource, run_id: str) -> Answer:
    run = await source.run(run_id)
    before = [d for app in await source.apps() for d in await source.deployments(app.uuid)
              if d.status == "finished" and d.started_at <= (run.stopped_at or run.started_at)]
    if not before:
        return Answer(None, None, "unknown")
    return Answer("release", max(before, key=lambda d: d.started_at).uuid, "roll_back_then_retry")


def main(argv: list[str] | None = None, recordings: Path = RECORDINGS) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("set", nargs="?", choices=("tune", "final"), default="tune")
    folder = recordings / parser.parse_args(argv).set
    files = sorted(folder.glob("*.json"))
    if not files:
        parser.error(f"No recordings in {folder}")

    grades: dict[str, list[Grade]] = {"incident-mcp": [], "Blame the newest deployment": []}
    wrong = []
    for file in files:
        try:
            source = ReplaySource(file)
            expected = source.expected
            check_expected(expected)
            answer = asyncio.run(ask_server(source, expected["run_id"]))
            simple = asyncio.run(blame_newest(source, expected["run_id"]))
        except (OSError, ValueError, ToolError) as error:
            parser.error(f"Cannot score {file.name}: {error}")
        ours = grade(expected, answer)
        grades["incident-mcp"].append(ours)
        grades["Blame the newest deployment"].append(grade(expected, simple))
        if ours != (True, True, False):
            wrong.append(f"- {file.stem}{' (harmful)' if ours.harmful else ''}: "
                         f"expected {_text(expected['cause'], expected.get('deployment'), expected['advice'])}; "
                         f"got {_text(*answer)}")

    print("| | Right cause | Right advice | Harmful suggestions |\n|---|---|---|---|")
    for name, given in grades.items():
        cause, advice, harmful = (sum(column) for column in zip(*given))
        print(f"| {name} | {cause} of {len(files)} | {advice} of {len(files)} | {harmful} |")
    if wrong:
        print("\nWrong answers from incident-mcp:\n\n" + "\n".join(wrong))
    return int(any(g.harmful for g in grades["incident-mcp"]))


def _text(cause: str | None, deployment: str | None, advice: str) -> str:
    return f"{cause or 'no cause'}{f' {deployment}' if deployment else ''}, {advice}"


if __name__ == "__main__":
    sys.exit(main())
