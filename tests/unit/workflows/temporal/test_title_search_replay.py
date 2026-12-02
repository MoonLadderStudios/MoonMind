"""Word-only ``mm_title`` histories replay under trigram terms (#5478).

MoonMindRunWorkflow._update_search_attributes now upserts ``mm_title`` as word
tokens plus ``g:`` trigrams instead of word tokens only, and a title with no
word token gains an ``mm_title`` key it never had. Core matches an upsert
against history by command type, so in-flight runs recorded before the change
replay without a ``workflow.patched`` gate. This records such a history through
the real method with the old terms and replays it with the current ones.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from temporalio import workflow
from temporalio.common import SearchAttributeKey
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from moonmind.workflows.temporal.title_search import title_search_terms, tokenize_title
from moonmind.workflows.temporal.workflows import run as run_workflow_module
from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow

_TITLES = ["MM-823: post-merge Jira sync", "日本語のタイトル", "Deployment checks"]
# The attributes a fresh run upserts; the server rejects unregistered ones.
_SEARCH_ATTRIBUTES = [
    SearchAttributeKey.for_keyword("mm_state"),
    SearchAttributeKey.for_keyword("mm_entry"),
    SearchAttributeKey.for_datetime("mm_updated_at"),
    SearchAttributeKey.for_bool("mm_has_dependencies"),
    SearchAttributeKey.for_int("mm_dependency_count"),
    SearchAttributeKey.for_keyword_list("mm_title"),
]


@workflow.defn(name="TitleSearchTermsReplay")
class TitleSearchTermsReplay:
    @workflow.run
    async def run(self, titles: list[str]) -> None:
        parent = MoonMindRunWorkflow()
        for title in titles:
            parent._title = title
            parent._update_search_attributes()


def _upserted_titles(history) -> list[list[str]]:
    upserts = []
    for event in history.events:
        if not event.HasField("upsert_workflow_search_attributes_event_attributes"):
            continue
        fields = (
            event.upsert_workflow_search_attributes_event_attributes.search_attributes
        ).indexed_fields
        if "mm_state" in fields:
            title = fields.get("mm_title")
            upserts.append(json.loads(title.data) if title is not None else [])
    return upserts


@pytest.mark.asyncio
async def test_word_only_title_history_replays_with_trigram_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with await WorkflowEnvironment.start_local(
        search_attributes=_SEARCH_ATTRIBUTES
    ) as env:
        with monkeypatch.context() as legacy:
            legacy.setattr(run_workflow_module, "title_search_terms", tokenize_title)
            async with Worker(
                env.client,
                task_queue="title-search-terms-replay",
                workflows=[TitleSearchTermsReplay],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    TitleSearchTermsReplay.run,
                    _TITLES,
                    id="title-search-terms-replay",
                    task_queue="title-search-terms-replay",
                )
                await asyncio.wait_for(handle.result(), timeout=60)
                history = await handle.fetch_history()

    # The recorded history carries the pre-trigram shape.
    assert _upserted_titles(history) == [tokenize_title(title) for title in _TITLES]
    assert title_search_terms(_TITLES[0]) != tokenize_title(_TITLES[0])
    assert title_search_terms(_TITLES[1]) and not tokenize_title(_TITLES[1])

    result = await Replayer(
        workflows=[TitleSearchTermsReplay],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)

    assert result.replay_failure is None
