import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';

import type { BootPayload } from '../boot/parseBootPayload';
import { navigateTo } from '../lib/navigation';
import { DASHBOARD_UI_INFO_QUERY_KEY } from '../lib/sharedQueryKeys';
import { act, fireEvent, renderWithClient, screen, waitFor, within } from '../utils/test-utils';
import { DashboardApp } from './dashboard-app';

// One app instance and one QueryClient across pages, as the served SPA runs:
// a change saved on Settings or Skills must reach Create when the operator
// returns through the nav, without a reload or waiting out a stale window.

type FakeProfile = {
  profile_id: string;
  runtime_id: string;
  provider_id: string;
  account_label: string;
  credential_source: string;
  runtime_materialization_mode: string;
  secret_refs: Record<string, string>;
  max_parallel_runs: number;
  cooldown_after_429_seconds: number;
  rate_limit_policy: string;
  enabled: boolean;
  launch_ready: boolean;
  is_default: boolean;
  priority: number;
};

function profile(profileId: string, overrides: Partial<FakeProfile> = {}): FakeProfile {
  return {
    profile_id: profileId,
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    account_label: profileId,
    credential_source: 'none',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
    launch_ready: true,
    is_default: false,
    priority: 100,
    ...overrides,
  };
}

function claudeProfile(profileId: string, overrides: Partial<FakeProfile> = {}): FakeProfile {
  return profile(profileId, { runtime_id: 'claude_code', provider_id: 'anthropic', ...overrides });
}

const presetField = (value: unknown, editable = true) => ({
  value,
  source: 'test_policy',
  editable,
  required: false,
  lock_reason: editable ? null : 'Backend controlled.',
});

const creationPreset = {
  version: 'provider-profile-create-v1-test',
  supported: true,
  runtime_id: 'codex_cli',
  provider_id: 'openai',
  authentication_method: 'api_key',
  fields: {
    credential_source: presetField('none', false),
    runtime_materialization_mode: presetField('api_key_env', false),
    secret_refs: presetField({}),
    volume_ref: presetField(null, false),
    volume_mount_path: presetField(null, false),
    max_parallel_runs: presetField(1),
    cooldown_after_429_seconds: presetField(300),
    rate_limit_policy: presetField('backoff'),
    enabled: presetField(true, false),
    is_default: presetField(false),
    command_behavior: presetField({ auth_strategy: 'api_key_env' }, false),
    user_tags: presetField([]),
    priority: presetField(100),
    clear_env_keys: presetField([], false),
  },
  diagnostics: [],
  manual_creation_allowed: false,
  required_manual_fields: [],
};

const tierCapabilities = {
  version: 'tier-cap-v1-test',
  profile_id: null,
  runtime_id: 'codex_cli',
  provider_id: 'openai',
  evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: false },
  tier_constraints: { min_count: 1, max_count: null },
  model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available', recommended: true }] },
  effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }] },
  diagnostics: [],
};

function settingDescriptor(key: string, title: string, extra: Record<string, unknown>) {
  return {
    key, title, category: 'Workflow', section: 'user-workspace', description: null,
    effective_value: null, source: 'config_or_default', source_explanation: 'Resolved from application settings.',
    apply_mode: 'next_workflow', activation_state: 'active', active: true, sensitive: false, read_only: false,
    requires_reload: false, requires_worker_restart: false, requires_process_restart: false, applies_to: [],
    order: 10, audit: { store_old_value: true, store_new_value: true, redact: false }, value_version: 1,
    diagnostics: [], ...extra,
  };
}

function jsonResponse(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Server state the fake API reads and the pages' saves change. */
let server: {
  profiles: FakeProfile[];
  skills: string[];
  defaultRuntime: string;
  defaultProfileRef: string | null;
  settingsVersion: number;
  submissions: Array<{ payload: { task: { instructions?: string; runtime?: { mode?: string; profileId?: string } } } }>;
  executions: Record<string, unknown>;
};

function uiInfo() {
  return {
    app: 'moonmind',
    buildId: 'cross-page-freshness-test',
    apiBase: '/api',
    features: {
      workflowList: true,
      workflowActions: true,
      skills: true,
      settingsProvidersSecrets: true,
    },
    limits: {},
    endpoints: {},
    dashboardConfig: {
      features: { temporalDashboard: { temporalTaskEditing: true } },
      sources: {
        temporal: { create: '/api/executions', list: '/api/executions', artifactCreate: '/api/artifacts' },
        github: { branches: '/api/github/branches?repository={repository}' },
      },
      system: {
        defaultRepository: 'MoonLadderStudios/MoonMind',
        defaultAgentRuntime: server.defaultRuntime,
        defaultPublishMode: 'pr',
        supportedAgentRuntimes: ['codex_cli', 'claude_code'],
        providerProfiles: {
          list: '/api/v1/provider-profiles',
          defaultProfileRef: server.defaultProfileRef,
        },
      },
    },
  };
}

function settingsCatalog() {
  return {
    section: 'user-workspace',
    categories: {
      Workflow: [
        settingDescriptor('workflow.default_runtime', 'Default Harness', {
          type: 'enum', ui: 'select', effective_value: server.defaultRuntime,
          value_version: server.settingsVersion,
          options: [{ value: 'codex_cli', label: 'Codex' }, { value: 'claude_code', label: 'Claude Code' }],
        }),
        settingDescriptor('workflow.default_provider_profile_ref', 'Default Provider Profile', {
          type: 'string', ui: 'provider_profile_picker', order: 70,
          effective_value: server.defaultProfileRef, value_version: server.settingsVersion,
        }),
      ],
    },
  };
}

async function fakeApi(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input);
  const method = init?.method ?? 'GET';
  if (url === '/api/ui/info') return jsonResponse(uiInfo());

  if (url === '/api/v1/provider-profiles/creation-choices') {
    return jsonResponse({
      version: 'provider-profile-creation-v1',
      profile_id_max_length: 128,
      harnesses: [{
        runtime_id: 'codex_cli',
        label: 'Codex CLI',
        providers: [{ provider_id: 'openai', label: 'OpenAI' }],
        custom_provider_allowed: false,
      }],
    });
  }
  if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
    return jsonResponse({
      version: creationPreset.version,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      supported: true,
      authentication_methods: [{
        id: 'api_key',
        label: 'API key',
        setup_action: 'api_key',
        // Saving completes creation; no guided credential step follows.
        launch_ready_after_setup: false,
        fields: creationPreset.fields,
        secret_roles: [],
        imported_volume: { supported: false, mount_path: null, source: 'test_policy', lock_reason: 'Not used.' },
      }],
      diagnostics: [],
    });
  }
  if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) return jsonResponse(creationPreset);
  if (url.startsWith('/api/v1/provider-profiles/capabilities?') || /\/api\/v1\/provider-profiles\/[^/?]+\/capabilities/.test(url)) {
    return jsonResponse(tierCapabilities);
  }
  if (url === '/api/v1/provider-profiles' && method === 'POST') {
    const body = JSON.parse(String(init?.body)) as { profile_id: string };
    const saved = profile(body.profile_id);
    server.profiles = [...server.profiles, saved];
    return jsonResponse(saved, 201);
  }
  if (url.startsWith('/api/v1/provider-profiles')) return jsonResponse(server.profiles);
  if (url === '/api/v1/secrets') return jsonResponse({ items: [] });

  if (url.startsWith('/api/v1/settings/catalog')) return jsonResponse(settingsCatalog());
  if (url === '/api/v1/settings/validate') return jsonResponse({ accepted: true, issues_by_key: {} });
  if (url === '/api/v1/settings' && method === 'PATCH') {
    const body = JSON.parse(String(init?.body)) as { changes: Record<string, unknown> };
    if ('workflow.default_runtime' in body.changes) {
      server.defaultRuntime = String(body.changes['workflow.default_runtime']);
    }
    if ('workflow.default_provider_profile_ref' in body.changes) {
      server.defaultProfileRef = body.changes['workflow.default_provider_profile_ref'] as string | null;
    }
    server.settingsVersion += 1;
    return jsonResponse({ accepted: true });
  }

  if (url === '/api/workflows/skills' && method === 'POST') {
    const body = JSON.parse(String(init?.body)) as { name: string };
    server.skills = [...server.skills, body.name];
    return jsonResponse({ id: body.name }, 201);
  }
  if (url.startsWith('/api/workflows/skills?includeContent=true')) {
    return jsonResponse({
      items: { worker: server.skills },
      legacyItems: server.skills.map((id) => ({ id, description: `${id} skill`, markdown: `# ${id}` })),
    });
  }
  if (url.startsWith('/api/workflows/skills')) {
    return jsonResponse({ items: { worker: server.skills } });
  }

  const detail = url.match(/^\/api\/executions\/([^/?]+)\?source=temporal$/);
  if (detail?.[1] && server.executions[decodeURIComponent(detail[1])]) {
    return jsonResponse(server.executions[decodeURIComponent(detail[1])]);
  }
  if (url === '/api/executions' && method === 'POST') {
    server.submissions.push(JSON.parse(String(init?.body)));
    return jsonResponse({ workflowId: `mm:fresh-${server.submissions.length}` }, 201);
  }
  if (url.startsWith('/api/github/branches')) {
    return jsonResponse({ items: [{ value: 'main', label: 'main', source: 'github' }], defaultBranch: 'main', error: null });
  }
  if (url === '/mcp/tools') return jsonResponse({ tools: [] });
  return jsonResponse({ items: [] });
}

const payload: BootPayload = { page: 'dashboard', apiBase: '/api' };
let fetchSpy: MockInstance;

beforeEach(() => {
  server = {
    profiles: [profile('codex-existing')],
    skills: ['existing-skill'],
    defaultRuntime: 'codex_cli',
    defaultProfileRef: null,
    settingsVersion: 1,
    submissions: [],
    executions: {},
  };
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.history.replaceState({}, '', '/workflows/new');
  fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(fakeApi);
});

afterEach(() => {
  fetchSpy.mockRestore();
  window.sessionStorage.clear();
  window.localStorage.clear();
  window.history.replaceState({}, '', '/');
});

async function createProviderProfileSelect(): Promise<HTMLSelectElement> {
  return (await screen.findByLabelText('Provider Profile', {}, { timeout: 10_000 })) as HTMLSelectElement;
}

function capabilityReads(profileId: string): number {
  return fetchSpy.mock.calls.filter(([input]) =>
    String(input) === `/api/v1/provider-profiles/${profileId}/capabilities`).length;
}

function optionValues(select: HTMLSelectElement): string[] {
  return Array.from(select.options).map((option) => option.value);
}

/** Leave Create for another page without a reload. */
function navigateInApp(path: string) {
  act(() => navigateTo(path));
}

/** Return to Create the way an operator does: through the nav. */
async function returnToCreateThroughNav() {
  fireEvent.click(screen.getByRole('link', { name: 'Create' }));
  await waitFor(() => expect(window.location.pathname).toBe('/workflows/new'));
}

async function chooseOption(label: string, value: string) {
  await waitFor(() =>
    expect(
      Array.from((screen.getByLabelText(label) as HTMLSelectElement).options).some((option) => option.value === value),
    ).toBe(true),
  );
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

describe('a change saved on another page reaches an open Create form', () => {
  it('lists a Provider Profile saved in Settings when the operator returns to Create', async () => {
    renderWithClient(<DashboardApp payload={payload} />);

    const before = await createProviderProfileSelect();
    await waitFor(() => expect(optionValues(before)).toContain('codex-existing'));
    expect(optionValues(before)).not.toContain('codex-added');
    // Create also reads the selected profile's model capabilities.
    await waitFor(() => expect(capabilityReads('codex-existing')).toBeGreaterThan(0));
    const capabilityReadsBeforeSave = capabilityReads('codex-existing');

    navigateInApp('/settings/providers-secrets');
    fireEvent.click(await screen.findByRole('button', { name: 'Add profile' }, { timeout: 10_000 }));
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'codex-added' } });
    await chooseOption('Harness', 'codex_cli');
    await chooseOption('Provider', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    const create = screen.getByRole('button', { name: 'Create profile' });
    await waitFor(() => expect((create as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(create);
    await screen.findByText('Profile "codex-added" saved.');
    expect(server.profiles.map((item) => item.profile_id)).toContain('codex-added');

    await returnToCreateThroughNav();
    const after = await createProviderProfileSelect();
    await waitFor(() => expect(optionValues(after)).toContain('codex-added'));
    await waitFor(() => expect(capabilityReads('codex-existing')).toBeGreaterThan(capabilityReadsBeforeSave));
    fireEvent.change(after, { target: { value: 'codex-added' } });
    expect(after.value).toBe('codex-added');
  }, 30_000);

  it('offers a Skill added on the Skills page when the operator returns to Create', async () => {
    renderWithClient(<DashboardApp payload={payload} />);

    const skillInput = await screen.findByLabelText('Step 1 action', {}, { timeout: 10_000 });
    fireEvent.pointerDown(skillInput);
    await screen.findByRole('option', { name: 'existing-skill, Skill' });
    expect(screen.queryByRole('option', { name: 'fresh-skill, Skill' })).toBeNull();

    navigateInApp('/skills');
    // The masthead trigger opens the drawer the loaded Skills page owns.
    await screen.findByLabelText('Open skill existing-skill', {}, { timeout: 10_000 });
    fireEvent.click(screen.getByRole('button', { name: 'Create New Skill' }));
    const drawer = await screen.findByRole('dialog', { name: 'Create or upload skill' });
    fireEvent.change(within(drawer).getByLabelText('Skill Name'), { target: { value: 'fresh-skill' } });
    fireEvent.change(within(drawer).getByLabelText('Skill Markdown'), { target: { value: '# Fresh skill' } });
    fireEvent.click(within(drawer).getByRole('button', { name: 'Save Skill' }));
    await waitFor(() => expect(window.location.pathname).toBe('/skills/fresh-skill'));
    expect(server.skills).toContain('fresh-skill');

    await returnToCreateThroughNav();
    const returnedSkillInput = await screen.findByLabelText('Step 1 action', {}, { timeout: 10_000 });
    fireEvent.pointerDown(returnedSkillInput);
    await screen.findByRole('option', { name: 'existing-skill, Skill' });
    expect(await screen.findByRole('option', { name: 'fresh-skill, Skill' })).toBeTruthy();
  }, 30_000);

  it('starts Create from a new-work default changed in Settings', async () => {
    server.profiles = [profile('codex-alpha'), profile('codex-beta')];
    server.defaultProfileRef = 'codex-alpha';
    renderWithClient(<DashboardApp payload={payload} />);

    const before = await createProviderProfileSelect();
    await waitFor(() => expect(before.value).toBe('codex-alpha'));

    navigateInApp('/settings/providers-secrets');
    const card = await screen.findByRole('region', { name: 'Defaults for new work' }, { timeout: 10_000 });
    const picker = (await within(card).findByLabelText('Default for new work')) as HTMLSelectElement;
    await waitFor(() => expect(picker.value).toBe('profile:codex-alpha'));
    fireEvent.change(picker, { target: { value: 'profile:codex-beta' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Save' }));
    await screen.findByText('Defaults saved');
    expect(server.defaultProfileRef).toBe('codex-beta');

    await returnToCreateThroughNav();
    const after = await createProviderProfileSelect();
    await waitFor(() => expect(after.value).toBe('codex-beta'));
  }, 30_000);
});

// MoonLadderStudios/MoonMind#5665: Create must show and submit the saved
// default for new work. A harness-only default names a harness, so the account
// is that harness's preferred profile, as the launch path picks it, even when
// another harness's default profile is listed first.
describe('a fresh Create uses the default for new work', () => {
  beforeEach(() => {
    server.profiles = [
      profile('codex-default', { is_default: true }),
      claudeProfile('claude-backup', { priority: 50 }),
      claudeProfile('claude-preferred', { is_default: true }),
    ];
    server.defaultRuntime = 'claude_code';
  });

  async function expectCreatePair(runtimeId: string, profileId: string) {
    await createProviderProfileSelect();
    const pair = () => [
      (screen.getByLabelText('Harness') as HTMLSelectElement).value,
      (screen.getByLabelText('Provider Profile') as HTMLSelectElement).value,
    ];
    await waitFor(() => expect(pair()).toEqual([runtimeId, profileId]));
    // An unset profile briefly displays the first option; the settled pair must hold.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
    expect(pair()).toEqual([runtimeId, profileId]);
  }

  async function submitCreate(instructions: string) {
    fireEvent.change(await screen.findByLabelText('Instructions'), { target: { value: instructions } });
    const before = server.submissions.length;
    const start = screen.getByRole('button', { name: 'Start Workflow' }) as HTMLButtonElement;
    await waitFor(() => expect(start.disabled).toBe(false));
    fireEvent.click(start);
    await waitFor(() => expect(server.submissions).toHaveLength(before + 1));
    // Create opens the new workflow. The URL changes before the workflow page
    // renders, and until then the submitted form stays mounted, so wait for it
    // to leave as an operator would before returning to Create.
    await waitFor(() => expect(window.location.pathname).toBe(`/workflows/mm%3Afresh-${before + 1}`));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Start Workflow' })).toBeNull(), { timeout: 10_000 });
    return server.submissions.at(-1)!.payload.task.runtime;
  }

  async function refetchUiInfo(queryClient: { invalidateQueries: (filters: { queryKey: readonly unknown[] }) => Promise<void> }) {
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: DASHBOARD_UI_INFO_QUERY_KEY });
    });
  }

  async function saveDefaultInSettings(selection: string) {
    navigateInApp('/settings/providers-secrets');
    const card = await screen.findByRole('region', { name: 'Defaults for new work' }, { timeout: 10_000 });
    const picker = (await within(card).findByLabelText('Default for new work')) as HTMLSelectElement;
    await waitFor(() => expect(optionValues(picker)).toContain(selection));
    const version = server.settingsVersion;
    fireEvent.change(picker, { target: { value: selection } });
    fireEvent.click(within(card).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(server.settingsVersion).toBe(version + 1));
    await waitFor(() => expect(within(card).queryByRole('button', { name: 'Save' })).toBeNull());
  }

  it('shows and submits the default pair on a direct visit, from Workflows, after another pair, and after a cold reload', async () => {
    const firstApp = renderWithClient(<DashboardApp payload={payload} />);

    await expectCreatePair('claude_code', 'claude-preferred');
    expect(await submitCreate('Direct visit.')).toMatchObject({ mode: 'claude_code', profileId: 'claude-preferred' });

    navigateInApp('/workflows');
    await returnToCreateThroughNav();
    await expectCreatePair('claude_code', 'claude-preferred');

    // Work submitted with another pair does not carry into the next Create.
    fireEvent.change(screen.getByLabelText('Harness'), { target: { value: 'codex_cli' } });
    fireEvent.change(await createProviderProfileSelect(), { target: { value: 'codex-default' } });
    await expectCreatePair('codex_cli', 'codex-default');
    expect(await submitCreate('Another pair.')).toMatchObject({ mode: 'codex_cli', profileId: 'codex-default' });
    await returnToCreateThroughNav();
    await expectCreatePair('claude_code', 'claude-preferred');

    firstApp.unmount();
    window.history.replaceState({}, '', '/workflows/new');
    renderWithClient(<DashboardApp payload={payload} />);
    await expectCreatePair('claude_code', 'claude-preferred');
    expect(await submitCreate('Cold reload.')).toMatchObject({ mode: 'claude_code', profileId: 'claude-preferred' });
  }, 60_000);

  it('starts a fresh Create from the default after Rerun used another pair, and Rerun keeps its pair', async () => {
    server.executions['mm:recorded'] = {
      workflowId: 'mm:recorded',
      runId: 'mm:recorded-run',
      workflowType: 'MoonMind.UserWorkflow',
      state: 'completed',
      targetRuntime: 'codex_cli',
      repository: 'MoonLadderStudios/MoonMind',
      startingBranch: 'main',
      publishMode: 'pr',
      inputParameters: {
        targetRuntime: 'codex_cli',
        workflow: {
          instructions: 'Recorded instructions.',
          runtime: { mode: 'codex_cli', profileId: 'codex-default' },
          git: { startingBranch: 'main' },
          publish: { mode: 'pr' },
        },
      },
      actions: { canRerun: true, canEditForRerun: true },
    };
    const rerunPath = '/workflows/new?rerunExecutionId=mm%3Arecorded&mode=edit';
    window.history.replaceState({}, '', rerunPath);
    renderWithClient(<DashboardApp payload={payload} />);

    await waitFor(() =>
      expect((screen.getByLabelText('Instructions') as HTMLTextAreaElement).value).toBe('Recorded instructions.'),
      { timeout: 10_000 });
    await expectCreatePair('codex_cli', 'codex-default');

    await returnToCreateThroughNav();
    await expectCreatePair('claude_code', 'claude-preferred');
    expect((screen.getByLabelText('Instructions') as HTMLTextAreaElement).value).toBe('');
    expect(await submitCreate('Genuinely new work.')).toMatchObject({ mode: 'claude_code', profileId: 'claude-preferred' });

    navigateInApp(rerunPath);
    await waitFor(() =>
      expect((screen.getByLabelText('Instructions') as HTMLTextAreaElement).value).toBe('Recorded instructions.'));
    await expectCreatePair('codex_cli', 'codex-default');
  }, 60_000);

  it('reflects a harness change and a same-harness profile change saved in Settings', async () => {
    server.defaultRuntime = 'codex_cli';
    renderWithClient(<DashboardApp payload={payload} />);
    await expectCreatePair('codex_cli', 'codex-default');

    await saveDefaultInSettings('runtime:claude_code');
    expect(server.defaultRuntime).toBe('claude_code');
    await returnToCreateThroughNav();
    await expectCreatePair('claude_code', 'claude-preferred');

    await saveDefaultInSettings('profile:claude-backup');
    expect(server.defaultProfileRef).toBe('claude-backup');
    await returnToCreateThroughNav();
    await expectCreatePair('claude_code', 'claude-backup');
    expect(await submitCreate('Changed default.')).toMatchObject({ mode: 'claude_code', profileId: 'claude-backup' });
  }, 60_000);

  it('updates an open, untouched Create when the default changes elsewhere, and keeps an explicit choice', async () => {
    server.defaultRuntime = 'codex_cli';
    const { queryClient } = renderWithClient(<DashboardApp payload={payload} />);
    await expectCreatePair('codex_cli', 'codex-default');
    fireEvent.change(await screen.findByLabelText('Instructions'), { target: { value: 'Typed before the change.' } });

    // Saved in another tab; this tab refetches /api/ui/info on focus.
    server.defaultRuntime = 'claude_code';
    await refetchUiInfo(queryClient);
    await expectCreatePair('claude_code', 'claude-preferred');

    server.defaultProfileRef = 'claude-backup';
    await refetchUiInfo(queryClient);
    await expectCreatePair('claude_code', 'claude-backup');

    fireEvent.change(await createProviderProfileSelect(), { target: { value: 'claude-preferred' } });
    server.defaultRuntime = 'codex_cli';
    server.defaultProfileRef = null;
    await refetchUiInfo(queryClient);
    await expectCreatePair('claude_code', 'claude-preferred');
    expect(await submitCreate('Explicit choice.')).toMatchObject({ mode: 'claude_code', profileId: 'claude-preferred' });
  }, 60_000);
});
