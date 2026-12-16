"""Print what each given run was started with, as JSON by workflow id.

The two-owner journey pipes this into the API container. A scheduled run's detail
reports neither its connection nor its full request, so the journey reads the
start input Temporal recorded for that exact run.

Usage: python - WORKFLOW_ID RUN_ID [WORKFLOW_ID RUN_ID ...]
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from moonmind.workflows.temporal.client import TemporalClientAdapter


async def read_launches(
    adapter: TemporalClientAdapter, runs: list[tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    launches = {}
    for workflow_id, run_id in runs:
        admitted = await adapter.read_workflow_start_input(workflow_id, run_id=run_id)
        parameters = admitted.get("initial_parameters") or {}
        launches[workflow_id] = {
            "owner": admitted.get("owner_user_id") or None,
            "parameters": {
                key: parameters.get(key)
                for key in ("agentProfileSnapshot", "repository")
            },
        }
    return launches


def main(argv: list[str]) -> None:
    runs = list(zip(argv[::2], argv[1::2], strict=True))
    print(json.dumps(asyncio.run(read_launches(TemporalClientAdapter(), runs))))


if __name__ == "__main__":
    main(sys.argv[1:])
