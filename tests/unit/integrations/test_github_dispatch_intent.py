"""Fixture-only dispatch acceptance; no external network or credentials."""
import asyncio
import unittest
from datetime import datetime, timezone

from moonmind.integrations.github_dispatch_intent import (
    DispatchIntent, dispatch_once,
)


class MemoryOccurrence:
    def __init__(self):
        self.records = {}
        self.lock = asyncio.Lock()

    async def known_run_id(self, key):
        async with self.lock:
            return self.records.get(key)

    async def claim(self, key):
        async with self.lock:
            if key in self.records:
                return False, self.records[key]
            self.records[key] = None
            return True, None

    async def record_run(self, key, run_id):
        async with self.lock:
            old = self.records[key]
            if old is not None and old != run_id:
                raise ValueError('conflicting accepted run')
            self.records[key] = run_id


class FakeActions:
    def __init__(self, intent):
        self.intent = intent
        self.posts = 0
        self.direct = None
        self.listed = []
        self.by_id = {}

    async def post(self, intent):
        self.posts += 1
        await asyncio.sleep(0)
        if isinstance(self.direct, Exception):
            raise self.direct
        return self.direct

    async def list_runs(self, intent):
        if isinstance(self.listed, Exception):
            raise self.listed
        return self.listed

    async def get_run(self, run_id):
        return self.by_id[run_id]

    def run(self, run_id=42, **changes):
        data = dict(id=run_id, workflow_id=self.intent.workflow_id,
                    head_branch=self.intent.ref, event='workflow_dispatch',
                    display_title=self.intent.run_name, status='queued',
                    created_at='2027-01-01T20:00:00Z',
                    repository={'id': self.intent.repository_id},
                    actor={'login': 'fixture'})
        data.update(changes)
        return data


class DispatchIntentTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.intent = DispatchIntent(repository='org/repo', repository_id=3,
            workflow_id=8, ref='main', logical_slot='2027-01-01',
            expected_at=datetime(2027,1,1,20,tzinfo=timezone.utc),
            plan_only=True, inputs={'target': 'all'})
        self.store = MemoryOccurrence()
        self.git = FakeActions(self.intent)

    async def test_direct_response_id_is_recorded_even_before_listing(self):
        self.git.direct = 42
        self.git.by_id[42] = self.git.run()
        first = await dispatch_once(self.intent, self.store, self.git)
        second = await dispatch_once(self.intent, self.store, self.git)
        self.assertEqual(first.run_id, 42)
        self.assertEqual(second.run_id, 42)
        self.assertEqual(self.git.posts, 1)

    async def test_transient_initial_reconciliation_does_not_poison_occurrence(self):
        self.git.listed = TimeoutError()
        receipt = await dispatch_once(self.intent, self.store, self.git)
        self.assertEqual(receipt.reason, 'provider_reconciliation_unavailable')
        self.assertEqual(self.git.posts, 0)
        self.assertEqual(self.store.records, {})
        self.git.listed = []
        self.git.direct = 42
        self.git.by_id[42] = self.git.run()
        first = await dispatch_once(self.intent, self.store, self.git)
        self.git.listed = TimeoutError()
        retry = await dispatch_once(self.intent, self.store, self.git)
        self.assertEqual(first.run_id, 42)
        self.assertEqual(retry.run_id, 42)
        self.assertEqual(self.git.posts, 1)

    async def test_ambiguous_response_is_reconciliation_only(self):
        self.git.direct = TimeoutError()
        for _ in range(2):
            result = await dispatch_once(self.intent, self.store, self.git)
            self.assertEqual(result.state, 'uncertain')
        self.git.listed = TimeoutError()
        self.assertEqual((await dispatch_once(self.intent, self.store, self.git)).state, 'uncertain')
        self.assertEqual(self.git.posts, 1)
        self.git.listed = [self.git.run()]
        self.git.by_id[42] = self.git.run()
        self.assertEqual((await dispatch_once(self.intent, self.store, self.git)).run_id, 42)
        self.assertEqual(self.git.posts, 1)

    async def test_concurrent_invocation_posts_at_most_once(self):
        await asyncio.gather(*(dispatch_once(self.intent, self.store, self.git) for _ in range(5)))
        self.assertEqual(self.git.posts, 1)

    async def test_mismatch_and_multiple_candidates_fail_closed(self):
        await dispatch_once(self.intent, self.store, self.git)
        self.git.listed = [self.git.run(head_branch='other')]
        result = await dispatch_once(self.intent, self.store, self.git)
        self.assertEqual(result.state, 'uncertain')
        self.git.listed = [self.git.run(), self.git.run(43)]
        result = await dispatch_once(self.intent, self.store, self.git)
        self.assertEqual(result.state, 'uncertain')
        self.assertEqual(self.git.posts, 1)

    def test_reserved_inputs_and_untrusted_location_rejected(self):
        from dataclasses import replace
        for inputs in ({'plan_only': False}, {'expected_at': 'fake'}, {'run_name': 'fake'}):
            with self.assertRaises(ValueError):
                replace(self.intent, inputs=inputs)
        with self.assertRaises(ValueError):
            replace(self.intent, repository='https://evil.test/a')
        self.assertNotEqual(self.intent.effect_key, replace(self.intent, plan_only=False).effect_key)


class DispatchHTTPTest(unittest.IsolatedAsyncioTestCase):
    async def test_rest_identity_and_fixed_destination(self):
        import httpx
        from moonmind.integrations.github_dispatch_http import GitHubDispatchHTTP
        intent = DispatchIntent('org/repo', 3, 8, 'main', '2027-01-01',
            datetime(2027, 1, 1, 20, tzinfo=timezone.utc), True, {'target': 'all'})
        received = []
        def mock(request):
            import json
            received.append(request)
            assert request.url.host == 'api.github.com'
            if request.method == 'POST':
                body = json.loads(request.content)
                self.assertEqual(body['ref'], 'main')
                self.assertEqual(body['inputs']['plan_only'], True)
                self.assertEqual(body['inputs']['run_name'], intent.run_name)
                return httpx.Response(200, json={'workflow_run_id': 42, 'run_url': 'https://untrusted.example/secret'})
            if request.url.path == '/repos/org/repo':
                return httpx.Response(200, json={'id': 3, 'full_name':'org/repo'})
            if request.url.path.endswith('/workflows/8'):
                return httpx.Response(200, json={'id':8, 'path':'.github/workflows/daily.yml','state':'active'})
            if request.url.path.endswith('/workflows/8/runs'):
                return httpx.Response(200, json={'total_count':0, 'workflow_runs':[]})
            return httpx.Response(200, json=FakeActions(intent).run())
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
            api = GitHubDispatchHTTP(client, {'Authorization':'Bearer fixture'}, intent)
            await api.preflight('.github/workflows/daily.yml')
            result = await dispatch_once(intent, MemoryOccurrence(), api)
        self.assertEqual(result.run_id, 42)
        self.assertEqual(sum(req.method == 'POST' for req in received), 1)
        self.assertEqual(received[-1].url.path, '/repos/org/repo/actions/runs/42')

    async def test_incomplete_inventory_stops_post(self):
        import httpx
        from moonmind.integrations.github_dispatch_http import GitHubDispatchHTTP
        intent = DispatchIntent('org/repo', 3, 8, 'main', 'slot',
            datetime(2027, 1, 1, 20, tzinfo=timezone.utc), True, {})
        def mock(request):
            self.assertEqual(request.method, 'GET')
            return httpx.Response(200, json={'total_count':101, 'workflow_runs':[]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
            api = GitHubDispatchHTTP(client, {'Authorization':'Bearer fixture'}, intent)
            self.assertEqual((await dispatch_once(intent, MemoryOccurrence(), api)).state, 'uncertain')
