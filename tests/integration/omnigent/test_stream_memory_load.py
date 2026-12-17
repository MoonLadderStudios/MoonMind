"""A long turn needs no more memory than a short one, and loses nothing."""

import asyncio
import json
import sys

import pytest

from moonmind.omnigent import execute
from tests.helpers.omnigent_stream_load import CONDITIONS, measure

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci, pytest.mark.asyncio]

# Beside the full queue: the batch being committed and the frame just read.
QUEUE_BOUND = execute._STREAM_QUEUE_MAX_EVENTS + execute._JOURNAL_FLUSH_MAX_EVENTS + 1


async def _measure_in_own_process(frames: int, condition: str) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.helpers.omnigent_stream_load",
        "--frames",
        str(frames),
        "--condition",
        condition,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await process.communicate()
    assert process.returncode == 0, errors.decode()[-4000:]
    return json.loads(output.splitlines()[-1])


def _assert_nothing_lost(load: dict) -> None:
    assert load["status"] == "completed"
    assert load["posts"] == 1
    assert load["children"] == 1
    assert load["raw_frames_in_order"]
    # Every provider frame, the idle frame, and then the final snapshot.
    assert load["raw_frames_saved"] >= load["frames"] + 1
    assert load["normalized_events_saved"] == load["provider_events_indexed"]
    assert load["last_event"] == "session.final_snapshot"


@pytest.mark.timeout(400)
@pytest.mark.parametrize("condition", CONDITIONS)
async def test_memory_does_not_follow_the_length_of_a_turn(condition):
    short = await _measure_in_own_process(1_000, condition)
    long = await _measure_in_own_process(20_000, condition)
    print(json.dumps([short, long]))
    for load in (short, long):
        _assert_nothing_lost(load)
        assert load["queue_high_water_frames"] <= QUEUE_BOUND
    if condition == "outage":
        assert long["storage_writes_refused"] > 0
    # Holding the turn in memory took about 9 KiB for each event.
    assert long["peak_rss_growth_kib"] - short["peak_rss_growth_kib"] < 64 * 1024


@pytest.mark.timeout(120)
async def test_a_turn_is_recovered_from_postgres(tmp_path, control_plane_postgres_url):
    load = await measure(3_000, "retry", tmp_path, control_plane_postgres_url)
    _assert_nothing_lost(load)
