"""Exact-candidate verification disclosure read, including malformed receipts."""
from hashlib import sha256
from unittest.mock import AsyncMock

import httpx
import pytest

from moonmind.workflows.adapters.github_service import GitHubService


HEAD = "a" * 40
OTHER = "b" * 40


def _receipt(section, *, head=HEAD, author=42, tampered=False):
    digest = sha256(section.encode()).hexdigest()
    if tampered:
        digest = "c" * 64
    return {
        "user": {"id": author},
        "body": (
            f"<!-- moonmind:unverified:head={head}:sha256={digest} -->\n"
            f"## MoonMind verification disclosure for commit `{head}`\n\n"
            "The latest MoonMind disclosure for this commit supersedes earlier "
            "disclosures for the same commit; earlier comments and the initial "
            "PR description remain historical.\n\n"
            + (section or "This verification report records no Unverified criteria.")
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("comments", "expected"),
    [
        ([], None),
        ([_receipt("## Unverified criteria")], "## Unverified criteria"),
        ([_receipt("## Unverified criteria"), _receipt("")], ""),
        ([_receipt("## Unverified criteria"), _receipt("", head=OTHER)], "## Unverified criteria"),
        ([_receipt("## Unverified criteria"), _receipt("", author=99)], ValueError),
        ([_receipt("", tampered=True)], ValueError),
    ],
)
async def test_exact_head_disclosure(monkeypatch, comments, expected):
    async def read():
        service = GitHubService()
        reader = AsyncMock(return_value=("https://api.github.com", {"Authorization": "test"}))
        monkeypatch.setattr(service, "_repository_reader", reader)
        monkeypatch.setattr(service, "_operation_headers", AsyncMock(return_value=({"Authorization": "publisher"}, None)))
        result = await service.read_pull_request_verification_disclosure(
            "acme/repo", "https://github.com/acme/repo/pull/4",
            head_sha=HEAD, admitted_workflow_id="mm:parent",
        )
        reader.assert_awaited_once_with("acme/repo", None, "mm:parent")
        return result

    original_client = httpx.AsyncClient

    def handle(request):
        if request.url.path == "/user":
            assert request.headers["Authorization"] == "publisher"
            return httpx.Response(200, json={"id": 42})
        assert request.url.path == "/repos/acme/repo/issues/4/comments"
        assert request.url.params["page"] == "1"
        return httpx.Response(200, json=comments)

    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    if expected is ValueError:
        with pytest.raises(ValueError, match="digest|publisher"):
            await read()
    else:
        assert await read() == expected

@pytest.mark.asyncio
async def test_disclosure_reads_last_page_not_first_500(monkeypatch):
    service = GitHubService()
    monkeypatch.setattr(service, "_repository_reader", AsyncMock(return_value=("https://api.github.com", {})))
    monkeypatch.setattr(service, "_operation_headers", AsyncMock(return_value=({"Authorization": "publisher"}, None)))
    original_client = httpx.AsyncClient
    pages = []

    def handle(request):
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 42})
        page = int(request.url.params["page"])
        pages.append(page)
        if page == 1:
            return httpx.Response(200, json=[{"body": "noise"}] * 100, headers={"Link": '<https://api.github.com/repos/acme/repo/issues/4/comments?page=11>; rel="last"'})
        assert page == 11
        return httpx.Response(200, json=[_receipt("")])

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs))
    assert await service.read_pull_request_verification_disclosure(
        "acme/repo", "https://github.com/acme/repo/pull/4", head_sha=HEAD,
        admitted_workflow_id="mm:parent",
    ) == ""
    assert pages == [1, 11]
