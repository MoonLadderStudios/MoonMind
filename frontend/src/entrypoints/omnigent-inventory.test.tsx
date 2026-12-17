import { fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BrowserRouter } from 'react-router-dom';

import { renderWithClient } from '../utils/test-utils';
import { DashboardApp } from './dashboard-app';
import OmnigentInventoryPage from './omnigent-inventory';

describe('OmnigentInventoryPage', () => {
  const listResponse = [{
    profileId: 'codex-team',
    displayName: 'Team Codex',
    state: 'active',
    activeVersion: 2,
    defaultForRuntime: true,
    versions: [{
      version: 2,
      digest: `sha256:${'a'.repeat(64)}`,
      validationResult: { ready: true },
    }, {
      version: 1,
      digest: `sha256:${'b'.repeat(64)}`,
      validationResult: null,
    }],
  }];
  const renderPage = (payload: Parameters<typeof OmnigentInventoryPage>[0]['payload']) =>
    renderWithClient(<BrowserRouter><OmnigentInventoryPage payload={payload} /></BrowserRouter>);
  beforeEach(() => {
    window.history.replaceState({}, '', '/omnigent/agents');
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/omnigent/agent-profiles') {
        return { ok: true, json: async () => listResponse };
      }
      return {
        ok: true,
        json: async () => [{ id: 'agent-1', name: 'Codex', status: 'ready', description: 'Coding agent' }],
      };
    }));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('uses the advertised same-origin compact list once and keeps agent filters distinct', async () => {
    renderPage({
      page: 'omnigent-inventory',
      apiBase: '/api',
      features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });

    // Responsive DataTable renders rows twice in jsdom (table + cards, made
    // mutually exclusive only by the CSS breakpoint in real browsers), so
    // presence assertions use the plural queries here. The browser suite
    // (mobileOverflow.browser.test.tsx) proves exactly one representation is exposed per
    // width via computed display.
    expect((await screen.findAllByText('Codex')).length).toBeGreaterThanOrEqual(1);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch).toHaveBeenCalledWith('/api/omnigent/api/agents', { credentials: 'same-origin' });
    expect(fetch).toHaveBeenCalledWith('/api/omnigent/agent-profiles', { credentials: 'same-origin' });
    expect(screen.getAllByText('Team Codex').length).toBeGreaterThanOrEqual(1);
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'missing' } });
    expect((await screen.findAllByText('No agents match this filter.')).length).toBeGreaterThanOrEqual(1);
    expect(window.location.search).toContain('omnigent_agents_q=missing');
  });

  it('preserves the shell state when a list request fails', async () => {
    vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 503 } as Response);
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });
    expect((await screen.findAllByRole('alert')).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('heading', { name: 'Agents' })).toBeTruthy();
  });

  it('offers activation when a newer validated version is ready', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/omnigent/agent-profiles') {
        return {
          ok: true,
          json: async () => [{ ...listResponse[0], activeVersion: 1 }],
        } as Response;
      }
      return { ok: true, json: async () => [] } as Response;
    });
    renderPage({
      page: 'omnigent-inventory',
      apiBase: '/api',
      features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });

    fireEvent.click((await screen.findAllByRole('button', { name: 'More actions for Team Codex' }))[0]!);
    expect(screen.getByRole('menuitem', { name: 'Activate' })).toBeTruthy();
  });

  it('keeps execution configuration rows to View plus a short-label actions menu', async () => {
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });
    await screen.findAllByText('Team Codex');

    expect(screen.getAllByRole('button', { name: 'View Team Codex' }).length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByRole('button', { name: /as new version/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Clone/ })).toBeNull();

    fireEvent.click(screen.getAllByRole('button', { name: 'More actions for Team Codex' })[0]!);
    const labels = screen.getAllByRole('menuitem').map((item) => item.getAttribute('aria-label') ?? '');
    expect(labels).toEqual(expect.arrayContaining(['Clone', 'Validate', 'Smoke test', 'Disable', 'Deprecate']));
    for (const label of labels) {
      expect(label).not.toContain('Team Codex');
      expect(label.length).toBeLessThanOrEqual(20);
    }
  });

  it('keeps readiness failures beside the lifecycle actions', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/omnigent/agent-profiles') {
        return {
          ok: true,
          json: async () => [{ ...listResponse[0], versions: [{ ...listResponse[0]!.versions[0]!, validationResult: { ready: false } }] }],
        } as Response;
      }
      return { ok: true, json: async () => [] } as Response;
    });
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });

    const trigger = (await screen.findAllByRole('button', { name: 'More actions for Team Codex' }))[0]!;
    const actions = trigger.closest('.omnigent-inventory__row-actions') as HTMLElement;
    expect(actions.textContent).toContain('Validate before smoke test or activation');
  });

  it('keeps raw IDs, digests and usage JSON out of the default view', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/omnigent/agent-profiles') return { ok: true, json: async () => listResponse } as Response;
      if (url.endsWith('/usage')) {
        return { ok: true, json: async () => [{ consumerType: 'workflow', consumerId: 'mm:0f3a9c', version: 2, digest: 'sha256:abc', createdAt: '2026-10-01T00:00:00Z' }] } as Response;
      }
      if (url.endsWith('/audit')) {
        return { ok: true, json: async () => [{ action: 'activated', version: 2, actorId: 'user-77', metadata: { reason: 'rollout' }, createdAt: '2026-10-01T00:00:00Z' }] } as Response;
      }
      return { ok: true, json: async () => [{ id: '9f8e7d6c5b4a', name: 'Codex', status: 'ready' }] } as Response;
    });
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });
    await screen.findAllByText('Team Codex');

    const isDisclosed = (element: Element) => Boolean(element.closest('details:not([open])'));
    for (const raw of ['codex-team', '9f8e7d6c5b4a']) {
      for (const match of screen.queryAllByText(raw, { exact: false })) expect(isDisclosed(match)).toBe(true);
    }
    expect(screen.queryByText(/sha256:a{8}/)).toBeNull();
    expect(screen.queryByText('No summary provided.')).toBeNull();
    expect(screen.queryByText('Not reported')).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Freshness' })).toBeNull();

    fireEvent.click(screen.getAllByRole('button', { name: 'View Team Codex' })[0]!);
    expect(await screen.findByText('Workflow · version 2')).toBeTruthy();
    expect(await screen.findByText(/Activated · version 2/)).toBeTruthy();
    for (const raw of ['"consumerId"', '"actorId"']) {
      for (const match of screen.queryAllByText(raw, { exact: false })) expect(isDisclosed(match)).toBe(true);
    }
  });

  it('renders a single page heading and sets the tab title', async () => {
    document.title = '';
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });
    await screen.findAllByText('Team Codex');

    expect(screen.getAllByRole('heading', { level: 1 }).map((heading) => heading.textContent)).toEqual(['Agents']);
    expect(document.title).toBe('Agents | MoonMind');
  });

  it('creates a generic v2 profile through guided controls without client-authored authority', async () => {
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentAgents: true },
      initialData: { uiEndpoints: { omnigentAgents: '/api/omnigent/api/agents' } },
    });
    await screen.findAllByText('Team Codex');
    fireEvent.click(screen.getByRole('button', { name: 'Create Omnigent agent' }));
    expect(screen.queryByLabelText('Normalized profile document (JSON)')).toBeNull();
    expect(screen.queryByRole('option', { name: /Pi via Omnigent/ })).toBeNull();
    fireEvent.change(screen.getByLabelText('Profile id'), { target: { value: 'new-opencode' } });
    fireEvent.change(screen.getByLabelText('Display name'), { target: { value: 'New OpenCode' } });
    fireEvent.change(screen.getByLabelText('Default model'), { target: { value: 'opencode-go/test-model' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save immutable profile version' }));

    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url, init]) =>
      String(url) === '/api/omnigent/agent-profiles/guided' && (init as RequestInit | undefined)?.method === 'POST')).toBe(true));
    const call = vi.mocked(fetch).mock.calls.find(([url, init]) =>
      String(url) === '/api/omnigent/agent-profiles/guided' && (init as RequestInit | undefined)?.method === 'POST');
    const body = JSON.parse(String((call?.[1] as RequestInit).body));
    expect(body).toMatchObject({
      profileId: 'new-opencode', preset: 'opencode',
      defaultModel: 'opencode-go/test-model', launchPolicyRef: 'omnigent-on-demand@1',
      continuationCheckpoint: true, continuationBranch: true,
    });
    expect(body).not.toHaveProperty('implementationRef');
    expect(body).not.toHaveProperty('catalogRef');
    expect(body).not.toHaveProperty('materializerRef');
  });

  it('does not fetch policy actions without a capability contract', async () => {
    window.history.replaceState({}, '', '/omnigent/policies');
    renderPage({ page: 'omnigent-inventory', apiBase: '/api', features: { omnigentPolicies: false } });
    expect(screen.getByRole('alert').textContent).toContain('not available');
    await waitFor(() => expect(fetch).not.toHaveBeenCalled());
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('keeps policy deep links on the policies inventory', async () => {
    window.history.replaceState({}, '', '/omnigent/policies/default');
    renderPage({
      page: 'omnigent-inventory',
      apiBase: '/api',
      features: { omnigentPolicies: true },
      initialData: { uiEndpoints: { omnigentPolicies: '/api/omnigent/api/policies' } },
    });

    expect(await screen.findByRole('heading', { name: 'Policies' })).toBeTruthy();
    expect(fetch).toHaveBeenCalledWith('/api/omnigent/api/policies', { credentials: 'same-origin' });
  });

  it('explains policy versioning in plain language', async () => {
    window.history.replaceState({}, '', '/omnigent/policies');
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentPolicies: true },
      initialData: { uiEndpoints: { omnigentPolicies: '/api/omnigent/api/policies' } },
    });

    await screen.findAllByText('Codex');
    expect(document.body.textContent).not.toMatch(/policy editor API/i);
    expect(screen.getByText(/Saving a policy always creates a new version/)).toBeTruthy();
  });

  it('renders immutable policy inspection and lifecycle actions', async () => {
    window.history.replaceState({}, '', '/omnigent/policies');
    vi.mocked(fetch).mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith('/versions/2/usage')) return {
        ok: true, json: async () => ({
          policyRef: 'codex-on-demand@2', default: true,
          dependents: {
            hostBindings: ['oauth-host-codex'], hostBindingCount: 1,
            providerProfiles: ['codex-profile'], providerProfileCount: 1,
            workflows: ['workflow-1'], workflowCount: 1,
            bridgeSessions: ['bridge-1'], bridgeSessionCount: 1,
            activeBridgeSessions: ['bridge-1'], activeBridgeSessionCount: 1,
          },
          activationImpact: { willSwitchDefault: false, compatible: true, diagnostics: [] },
          unavailabilityBlockers: ['Switch the policy default before disabling or deprecating this version.'],
        }),
      } as Response;
      if (url.endsWith('/versions')) return {
        ok: true, json: async () => ({ items: [
          { policyId: 'codex-on-demand', version: 2, ref: 'codex-on-demand@2', state: 'active', digest: 'sha256:2',
            validation: { valid: true }, document: { host: { mode: 'on_demand_docker' } } },
          { policyId: 'codex-on-demand', version: 1, ref: 'codex-on-demand@1', state: 'superseded', digest: 'sha256:1',
            validation: { valid: true }, document: { host: { mode: 'on_demand_docker' } } },
        ] }),
      } as Response;
      if (url.endsWith('/audit')) return {
        ok: true, json: async () => ({ items: [
          { eventId: 'event-1', version: 2, type: 'default_changed', actor: 'operator', createdAt: '2026-01-01T00:00:00Z' },
        ] }),
      } as Response;
      return {
        ok: true,
        json: async () => ({ items: [{
          id: 'codex-on-demand', name: 'Codex on-demand', status: 'active', defaultVersion: 2,
          summary: 'Immutable policy authority', version: {
            validation: { valid: true }, document: { host: { mode: 'on_demand_docker' } },
          },
        }] }),
      } as Response;
    });
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentPolicies: true },
      initialData: { uiEndpoints: { omnigentPolicies: '/api/omnigent/policies' } },
    });
    expect((await screen.findAllByText('Codex on-demand')).length).toBeGreaterThanOrEqual(1);
    fireEvent.click(screen.getAllByRole('button', { name: 'Inspect' })[0]!);
    expect(screen.getByRole('region', { name: 'Immutable policy version' })).toBeTruthy();
    expect(screen.getByText('Validation: Valid')).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Activate / rollback' }).length).toBeGreaterThanOrEqual(1);
    expect(await screen.findByRole('button', { name: 'codex-on-demand@1 · superseded' })).toBeTruthy();
    expect(await screen.findByText(/default_changed/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Validate against deployment' })).toBeTruthy();
    expect(await screen.findByText('Dependent host profiles: 1')).toBeTruthy();
    expect(screen.getByText('oauth-host-codex')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Disable codex-on-demand@2' }) as HTMLButtonElement).disabled).toBe(true);
    const reasonId = screen.getByRole('button', { name: 'Disable codex-on-demand@2' }).getAttribute('aria-describedby');
    expect(reasonId).toBeTruthy();
    expect(document.getElementById(reasonId!)?.textContent).toContain('Switch the policy default before disabling');
    expect((screen.getByRole('button', { name: 'Deprecate codex-on-demand@2' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('keeps retired settings readable but out of new policy versions', async () => {
    window.history.replaceState({}, '', '/omnigent/policies');
    const historical = {
      host: { mode: 'on_demand_docker' },
      capture: {
        required: true, redaction: 'required', artifactClasses: ['events'],
        maxLogBytes: 4321000, evidenceCompleteness: 'required',
      },
      rag: { collectionRefs: ['workflow-default'], credentialRef: 'retrieval-profile' },
    };
    const supported = {
      host: { mode: 'on_demand_docker' }, capture: { required: true, redaction: 'required' },
    };
    const posted: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === 'POST') {
        posted.push({ url, body: JSON.parse(String(init.body)) as Record<string, unknown> });
        return { ok: true, json: async () => ({}) } as Response;
      }
      if (url.endsWith('/usage')) return { ok: false, status: 404, json: async () => ({}) } as Response;
      if (url.endsWith('/audit')) return { ok: true, json: async () => ({ items: [] }) } as Response;
      if (url.endsWith('/versions')) return {
        ok: true, json: async () => ({ items: [
          { policyId: 'codex-on-demand', version: 1, ref: 'codex-on-demand@1', state: 'active', digest: 'sha256:1',
            validation: { valid: true }, document: historical },
        ] }),
      } as Response;
      return {
        ok: true,
        json: async () => ({ items: [{
          id: 'codex-on-demand', name: 'Codex on-demand', status: 'active', defaultVersion: 1,
          summary: 'Immutable policy authority', version: { validation: { valid: true }, document: historical },
        }] }),
      } as Response;
    });
    renderPage({
      page: 'omnigent-inventory', apiBase: '/api', features: { omnigentPolicies: true },
      initialData: { uiEndpoints: { omnigentPolicies: '/api/omnigent/policies' } },
    });
    fireEvent.click((await screen.findAllByRole('button', { name: 'Inspect' }))[0]!);
    const detail = screen.getByRole('region', { name: 'Immutable policy version' });
    // The recorded version still shows exactly what it carried.
    expect(detail.textContent).toContain('retrieval-profile');
    expect(detail.textContent).toContain('4321000');
    expect(screen.queryByText(/context retrieval/i)).toBeNull();

    fireEvent.click(await screen.findByRole('button', { name: 'Edit as new version' }));
    const editor = screen.getByLabelText('Complete policy document (JSON)') as HTMLTextAreaElement;
    expect(JSON.parse(editor.value)).toEqual(supported);
    expect(screen.queryByText(/context retrieval/i)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Validate and save draft' }));
    await waitFor(() => expect(posted.length).toBe(1));
    expect(posted[0]!.url).toBe('/api/omnigent/policies/codex-on-demand/versions');
    expect(posted[0]!.body.document).toEqual(supported);
  });
  it('keeps the filter field mounted and focused inside the dashboard shell (MoonMind#4559)', async () => {
    vi.mocked(fetch).mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      const json = (value: unknown) => new Response(JSON.stringify(value), {
        headers: { 'Content-Type': 'application/json' },
      });
      if (url === '/api/ui/info') {
        return json({
          app: 'moonmind', apiBase: '/api', features: { omnigentAgents: true },
          endpoints: { omnigentAgents: '/api/omnigent/api/agents' },
        });
      }
      if (url.startsWith('/api/v1/provider-profiles')) return json([]);
      if (url === '/api/omnigent/agent-profiles') return json(listResponse);
      if (url === '/api/omnigent/api/agents') {
        return json([{ id: 'agent-1', name: 'Codex', status: 'ready', description: 'Coding agent' }]);
      }
      return json({ items: [] });
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
    await screen.findAllByText('Codex');
    const filter = screen.getByRole('searchbox');
    filter.focus();
    const requestsBefore = vi.mocked(fetch).mock.calls.length;

    fireEvent.change(filter, { target: { value: 'co' } });

    // Typing filters in place: the routed page is not remounted, so a phone
    // keyboard stays open and the inventory is not requested again.
    expect(screen.getByRole('searchbox')).toBe(filter);
    expect(document.activeElement).toBe(filter);
    expect(window.location.search).toContain('omnigent_agents_q=co');
    fireEvent.change(filter, { target: { value: 'missing' } });
    expect((await screen.findAllByText('No agents match this filter.')).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('searchbox')).toBe(filter);
    expect(vi.mocked(fetch).mock.calls.length).toBe(requestsBefore);
  });
});
