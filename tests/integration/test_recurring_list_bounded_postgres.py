"""The Schedules list's database queries order and filter on PostgreSQL as the list does.

MoonLadderStudios/MoonMind#5746: column sorts compare code points whatever a
column's collation, the ID matches in the form a row shows, and only the
page loads whole definitions.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from api_service.db import models
from tests.support.isolated_postgres import isolated_postgres
from tests.unit.api.routers.test_recurring_workflows import (
    _CountingTemporal,
    _list_api,
    _listed_schedule,
    _stored_definition,
    _walk,
    _whole_rows,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

_NAMES = ["a~b", "ab", "a b", "A-c", "ac", "Zeta", "_under", "50% off"]
_CRONS = ["*/5 * * * *", "0 9 * * *", "10 9 * * *", "0 10 * * *", "0 9-17 * * 1-5"]
_ZONES = ["UTC", "America/New_York", "Europe/Paris", "Etc/GMT+5", "Etc/GMT-5"]
_KEYS = {
    "updatedAt": lambda item: item.updated_at,
    "name": lambda item: item.name.lower(),
    "cron": lambda item: item.cron,
    "timezone": lambda item: item.timezone,
}


def _tables():
    tables = {models.RecurringWorkflowDefinition.__table__}
    while True:
        closure = tables | {
            fk.column.table for table in tables for fk in table.foreign_keys
        }
        if closure == tables:
            return list(tables)
        tables = closure


def _shown_text(item) -> str:
    return f"{item.name} {item.id} {item.description or ''}".lower()


async def test_database_list_queries_match_the_list_on_postgres(
    monkeypatch, control_plane_postgres_url
):
    monkeypatch.setenv("MOONMIND_TEST_POSTGRES_URL", control_plane_postgres_url)
    now = datetime.now(UTC)
    definitions = [
        _stored_definition(
            name=name,
            cron=_CRONS[index % len(_CRONS)],
            timezone=_ZONES[index % len(_ZONES)],
            description="Nightly CLEANUP" if index % 3 == 0 else None,
            enabled=index % 4 != 0,
            updated_at=now - timedelta(minutes=index % 3),
        )
        for index, name in enumerate(_NAMES * 2)
    ]
    theirs = [_stored_definition(owner_id="someone-else", name="ab theirs")]
    temporal = _CountingTemporal(
        listed={
            item.temporal_schedule_id: _listed_schedule(
                next_run=now + timedelta(hours=1)
            )
            for item in definitions + theirs
        }
    )
    probe = definitions[3]
    needles = [
        "%",
        "_",
        "A B",
        "~",
        "cleanup",
        str(probe.id)[6:12].upper(),
        f"{probe.name} {str(probe.id)[:4]}",
    ]
    reads: list = []
    shown = 0

    async with isolated_postgres(_tables()) as sessions:
        async with sessions() as session:
            # A locale-aware collation orders punctuation unlike code points.
            for column, length in (("name", 255), ("cron", 128), ("timezone", 128)):
                await session.execute(
                    text(
                        f"ALTER TABLE recurring_workflow_definitions ALTER COLUMN "
                        f'{column} TYPE varchar({length}) COLLATE "und-x-icu"'
                    )
                )
            session.add_all(definitions + theirs)
            await session.commit()

        async with _list_api(sessions, temporal, reads=reads) as get:
            for sort, key in _KEYS.items():
                for direction in ("asc", "desc"):
                    rows, pages = await _walk(get, sort=sort, sortDir=direction, limit=3)
                    shown += len(rows)
                    expected = sorted(
                        definitions,
                        key=lambda item: (key(item), str(item.id)),
                        reverse=direction == "desc",
                    )
                    assert [row["id"] for row in rows] == [
                        str(item.id) for item in expected
                    ], (sort, direction)
                    assert {page["count"] for page in pages} == {len(definitions)}
                    assert {page["activeCount"] for page in pages} == {12}

            for needle in needles:
                page = await get(schedule=needle, sort="name", sortDir="asc", limit=50)
                shown += len(page["items"])
                expected = sorted(
                    (item for item in definitions if needle.lower() in _shown_text(item)),
                    key=lambda item: (item.name.lower(), str(item.id)),
                )
                assert expected, needle
                assert [row["id"] for row in page["items"]] == [
                    str(item.id) for item in expected
                ], needle
                assert page["count"] == len(expected), needle

            for needle in ("etc/gmt+", "9-17", "* * europe"):
                page = await get(cadence=needle, limit=50)
                shown += len(page["items"])
                expected = {
                    str(item.id)
                    for item in definitions
                    if needle in f"{item.cron} {item.timezone}".lower()
                }
                assert expected, needle
                assert {row["id"] for row in page["items"]} == expected, needle

            # A runtime order and a target filter read narrow rows instead.
            rows, _ = await _walk(get, sort="nextRunAt", sortDir="asc", limit=5)
            shown += len(rows)
            assert [row["id"] for row in rows] == sorted(
                str(item.id) for item in definitions
            )
            page = await get(providerProfile="none", schedule="a", limit=50)
            assert page["items"] == [] and page["count"] == 0

    # Whole definitions were read only for the rows the pages showed.
    assert _whole_rows(reads) == shown
    assert temporal.describe_calls == []
