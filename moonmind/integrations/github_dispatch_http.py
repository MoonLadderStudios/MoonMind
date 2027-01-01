"""GitHub.com REST boundary for an admitted native dispatch intent.

A caller supplies a repository-bound token using the existing credential
issuer. Never pass provider-supplied URL values into authenticated requests.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Mapping

import httpx

from moonmind.integrations.github_dispatch_intent import DispatchIntent

_MAX_BYTES = 2 * 1024 * 1024


class GitHubDispatchHTTP:
    def __init__(self, client: httpx.AsyncClient, headers: Mapping[str, str], intent: DispatchIntent):
        if not headers.get('Authorization'):
            raise ValueError('An admitted Actions credential is required')
        self._client = client
        self._headers = dict(headers)
        self._intent = intent
        self._repository = f'https://api.github.com/repos/{intent.repository}'
        self._workflow = f'{self._repository}/actions/workflows/{intent.workflow_id}'
        self._verified = False

    def _check_intent(self, intent: DispatchIntent) -> None:
        if intent != self._intent:
            raise ValueError('Dispatch target changed after admission')

    async def _read_json(self, response: httpx.Response) -> dict[str, Any]:
        chunks = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > _MAX_BYTES:
                raise ValueError('GitHub dispatch metadata exceeds size bound')
            chunks.append(chunk)
        result = json.loads(b''.join(chunks))
        if not isinstance(result, dict):
            raise ValueError('Malformed GitHub dispatch metadata')
        return result

    async def _get(self, url: str, **kwargs: Any) -> dict[str, Any]:
        async with self._client.stream('GET', url, headers=self._headers, follow_redirects=False, **kwargs) as response:
            response.raise_for_status()
            return await self._read_json(response)

    async def preflight(self, workflow_path: str) -> None:
        repo = await self._get(self._repository)
        workflow = await self._get(self._workflow)
        if (repo.get('id') != self._intent.repository_id
            or str(repo.get('full_name', '')).casefold() != self._intent.repository.casefold()
            or workflow.get('id') != self._intent.workflow_id
            or workflow.get('path') != workflow_path
            or workflow.get('state') != 'active'):
            raise ValueError('GitHub repository/workflow identity or active state changed after admission')
        self._verified = True

    async def post(self, intent: DispatchIntent) -> int | None:
        self._check_intent(intent)
        if not self._verified:
            raise ValueError('GitHub workflow identity must be verified before dispatch')
        async with self._client.stream('POST', f'{self._workflow}/dispatches', headers=self._headers, follow_redirects=False, json={
            'ref': intent.ref, 'inputs': intent.dispatch_inputs, 'return_run_details': True,
        }) as response:
            response.raise_for_status()
            if response.status_code == 204:
                return None
            if response.status_code != 200:
                raise ValueError('Unsupported GitHub dispatch response')
            payload = await self._read_json(response)
            run_id = payload.get('workflow_run_id')
            if type(run_id) is not int or run_id <= 0:
                raise ValueError('Invalid returned GitHub run ID')
            return run_id

    async def list_runs(self, intent: DispatchIntent) -> list[Mapping[str, Any]]:
        self._check_intent(intent)
        start = intent.expected_at - timedelta(minutes=5)
        params = {'branch': intent.ref, 'event': 'workflow_dispatch',
                  'created': f'>={start.isoformat()}', 'per_page': 100}
        result = await self._get(f'{self._workflow}/runs', params=params)
        runs = result.get('workflow_runs')
        total = result.get('total_count')
        # An incomplete listing cannot prove a single match. Keep uncertain;
        # it never permits a repeat POST.
        if not isinstance(runs, list) or type(total) is not int or total != len(runs) or len(runs) > 100 or not all(isinstance(r, dict) for r in runs):
            raise ValueError('Incomplete or malformed GitHub workflow run listing')
        return runs

    async def get_run(self, run_id: int) -> Mapping[str, Any]:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError('Invalid GitHub run ID')
        return await self._get(f'{self._repository}/actions/runs/{run_id}')
