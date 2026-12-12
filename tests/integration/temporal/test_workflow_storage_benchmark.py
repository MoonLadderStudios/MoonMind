"""Repeated-repository storage workload, before and after (MoonMind#5656).

Runs ``tools/benchmark_workflow_storage.py`` and keeps its report under
``artifacts/storage-benchmark/`` for review. The assertions cover only the
deterministic counters; block I/O is reported, not asserted, because it is
container-wide.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.benchmark_workflow_storage import run_benchmark

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

REPORT = Path(__file__).resolve().parents[3] / "artifacts" / "storage-benchmark"


async def test_reuse_and_free_floor_reduce_retained_bytes_and_io(tmp_path: Path) -> None:
    report = await run_benchmark(tmp_path, files=1200, file_bytes=32 * 1024)
    REPORT.mkdir(parents=True, exist_ok=True)
    (REPORT / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )
    before, after = report["before"], report["after"]

    # Same workload, same archives.
    assert {k: v["archiveDigest"] for k, v in before["captures"].items()} == {
        k: v["archiveDigest"] for k, v in after["captures"].items()
    }
    # Unchanged retries, warm runs and the unchanged concurrent capture stop
    # rebuilding and re-uploading the archive.
    assert after["totals"]["archiveBuilds"] < before["totals"]["archiveBuilds"]
    # Identical blobs were already shared before; verification stops reading
    # them back once their bytes are proven unchanged.
    assert after["totals"]["storeWriteBytes"] <= before["totals"]["storeWriteBytes"]
    assert after["totals"]["storeReadBytes"] < before["totals"]["storeReadBytes"]
    assert after["totals"]["processReadBytes"] < before["totals"]["processReadBytes"]
    assert after["totals"]["processIoCalls"] < before["totals"]["processIoCalls"]
    # The cleanup window removes restorable local copies the percent gate kept.
    assert before["cleanupWindow"]["pressureEvictedRoots"] == 0
    assert after["cleanupWindow"]["pressureEvictedRoots"] > 0
    assert (
        after["retained"]["uniqueRetainedBytes"]
        < before["retained"]["uniqueRetainedBytes"]
    )
    assert after["restore"]["files"] == before["restore"]["files"] > 0
