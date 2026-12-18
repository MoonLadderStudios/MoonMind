"""One execution's artifact list on the production database dialect.

Paging compares stored link and creation timestamps in SQL, and the bulk hold
check correlates JSON and claim subqueries, so both run on PostgreSQL too.
"""

import pytest

from api_service.db.models import Base
from tests.support.isolated_postgres import isolated_postgres
from tests.unit.api.routers import test_execution_artifact_list as cases

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.reliability_journey,
]

per_item_reads = cases.per_item_reads


@pytest.fixture
def evidence_database():
    return lambda: isolated_postgres(list(Base.metadata.sorted_tables))


test_list_costs_fixed_statements_for_1_100_and_1000_items = (
    cases.test_list_costs_fixed_statements_for_1_100_and_1000_items
)
test_pages_reach_every_item_once_in_list_order = (
    cases.test_pages_reach_every_item_once_in_list_order
)
test_listing_matches_reading_each_artifact_alone = (
    cases.test_listing_matches_reading_each_artifact_alone
)
test_a_cursor_the_caller_cannot_read_answers_like_a_missing_run = (
    cases.test_a_cursor_the_caller_cannot_read_answers_like_a_missing_run
)
test_each_read_is_decided_once_per_request_and_caller = (
    cases.test_each_read_is_decided_once_per_request_and_caller
)
test_latest_report_is_the_newest_report_link = (
    cases.test_latest_report_is_the_newest_report_link
)
