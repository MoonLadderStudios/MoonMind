import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import type { ReactElement } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, it, expect, vi } from 'vitest';
import type { ProviderProfile } from './ProviderProfilesManager';
import {
  defaultFormState,
  ENROLLMENT_REQUEST_TIMEOUT_MS,
  ProviderProfilesManager,
  toFormState,
  parseCommandBehavior,
  parseTags,
  parsePriority,
  parseClearEnvKeys,
  resolveCreationAction,
  setupContinuationAvailableForCreate,
  captureSubmittedProfileOperation,
  saveResponseIdentityMatches,
  submissionOwnsCurrentForm,
  computeAdvancedPolicySummary,
  collectAdvancedControlDeviations,
  loadPersistedDefaultIntents,
  persistDefaultIntents,
  isLostSaveAcknowledgment,
  AmbiguousSaveAcknowledgmentError,
  resolveAdvancedRecommendedText,
  PENDING_DEFAULT_INTENT_STORAGE_KEY,
  PROVIDER_PROFILE_CREATION_CHOICES_QUERY_KEY,
  suggestProfileId,
} from './ProviderProfilesManager';
import { ApiError } from '../../lib/api/client';
import { PROVIDER_PROFILE_QUERY_KEY } from '../../lib/sharedQueryKeys';
import { MemoryRouter } from 'react-router-dom';
import { DashboardToastProvider } from '../dashboard/DashboardToast';
import { runtimeDefaultTierDraft } from '../../utils/providerProfileTiers';
import { SettingsDraftGuardProvider } from './SettingsDraftGuard';
import { findProfileAction, openProfileActions, profileAction, queryProfileAction } from './profileActionsTestHelpers';

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((settle) => {
    resolve = settle;
  });
  return { promise, resolve };
}

/** A response whose body decodes only when the test releases it. */
function deferredResponse(ok = true) {
  const body = deferred<unknown>();
  return {
    // Error bodies are read as text, so a failure also arrives on release.
    response: {
      ok,
      json: () => body.promise,
      text: async () => JSON.stringify(await body.promise),
    } as Response,
    release: (payload: unknown) => body.resolve(payload),
  };
}

/** A failed JSON API response; the request helper reads error bodies as text. */
function jsonErrorResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Backend creation choices (#4001) as the creation-choices endpoint projects them. */
const TEST_CREATION_CHOICES = {
  version: 'provider-profile-creation-v1',
  profile_id_max_length: 128,
  harnesses: [
    {
      runtime_id: 'codex_cli',
      label: 'Codex CLI',
      providers: [
        { provider_id: 'openai', label: 'OpenAI' },
        { provider_id: 'minimax', label: 'MiniMax' },
        { provider_id: 'openrouter', label: 'OpenRouter' },
      ],
      custom_provider_allowed: false,
    },
    {
      runtime_id: 'claude_code',
      label: 'Claude Code',
      providers: [
        { provider_id: 'anthropic', label: 'Anthropic' },
        { provider_id: 'minimax', label: 'MiniMax' },
      ],
      custom_provider_allowed: false,
    },
    {
      runtime_id: 'opencode',
      label: 'OpenCode',
      providers: [
        { provider_id: 'opencode', label: 'OpenCode' },
        { provider_id: 'opencode-go', label: 'OpenCode Go' },
      ],
      custom_provider_allowed: true,
    },
  ],
};

/** A client whose creation choices are already loaded, as after the first fetch. */
function choicesQueryClient() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  });
  queryClient.setQueryData(PROVIDER_PROFILE_CREATION_CHOICES_QUERY_KEY, TEST_CREATION_CHOICES);
  return queryClient;
}

async function chooseOption(label: string, value: string) {
  await waitFor(() =>
    expect(
      Array.from((screen.getByLabelText(label) as HTMLSelectElement).options).some(
        (option) => option.value === value,
      ),
    ).toBe(true),
  );
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

async function chooseHarnessAndProvider(runtimeId: string, providerId: string) {
  await chooseOption('Harness', runtimeId);
  await chooseOption('Provider', providerId);
}

async function chooseProvider(providerId: string) {
  await chooseOption('Provider', providerId);
}

/** Like `renderWithClient`, with the creation choices already loaded. */
function renderWithChoices(ui: ReactElement) {
  return render(
    <QueryClientProvider client={choicesQueryClient()}>
      <DashboardToastProvider>{ui}</DashboardToastProvider>
    </QueryClientProvider>,
  );
}

function renderProviderProfilesManager(profiles: ProviderProfile[] = []) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  });
  const onNotice = vi.fn();

  renderWithChoices(
    <ProviderProfilesManager
      profiles={profiles}
      secretSlugs={['OPENAI_API_KEY']}
      onNotice={onNotice}
      queryClient={queryClient}
      defaultTaskModelByRuntime={{}}
    />,
  );

  return { onNotice, queryClient };
}

function renderReadOnlyProviderProfilesManager(profiles: ProviderProfile[] = []) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  });
  const onNotice = vi.fn();

  renderWithChoices(
    <ProviderProfilesManager
      profiles={profiles}
      secretSlugs={['OPENAI_API_KEY']}
      onNotice={onNotice}
      queryClient={queryClient}
      defaultTaskModelByRuntime={{}}
      canWriteProviderProfiles={false}
    />,
  );

  return { onNotice, queryClient };
}

function renderProviderProfilesManagerWithQuery(profiles: ProviderProfile[] = []) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
      },
    },
  });
  queryClient.setQueryData(PROVIDER_PROFILE_QUERY_KEY, profiles);
  queryClient.setQueryData(PROVIDER_PROFILE_CREATION_CHOICES_QUERY_KEY, TEST_CREATION_CHOICES);
  const onNotice = vi.fn();

  function ProviderProfilesHarness() {
    const { data = [] } = useQuery<ProviderProfile[]>({
      queryKey: PROVIDER_PROFILE_QUERY_KEY,
      queryFn: async () => queryClient.getQueryData<ProviderProfile[]>(PROVIDER_PROFILE_QUERY_KEY) ?? profiles,
      initialData: profiles,
      staleTime: Infinity,
    });

    return (
      <ProviderProfilesManager
        profiles={data}
        secretSlugs={['OPENAI_API_KEY']}
        onNotice={onNotice}
        queryClient={queryClient}
        defaultTaskModelByRuntime={{}}
      />
    );
  }

  render(
    <QueryClientProvider client={queryClient}>
      <ProviderProfilesHarness />
    </QueryClientProvider>,
  );

  return { onNotice, queryClient };
}

describe('defaultFormState', () => {
  it('includes advanced fields with correct defaults', () => {
    const state = defaultFormState();

    expect(state.commandBehavior).toBe('{}');
    expect(state.tagsText).toBe('');
    expect(state.priority).toBe('');
    expect(state.clearEnvKeysText).toBe('');
    expect(state.accountLabel).toBe('');
    expect(state.defaultEffort).toBe('');
    expect(state.isDefault).toBe(false);
  });

  it('does not guess backend-owned creation policy', () => {
    const state = defaultFormState();

    expect(state.profileId).toBe('');
    expect(state.runtimeId).toBe('');
    expect(state.providerId).toBe('');
    expect(state.authenticationMethod).toBe('');
    expect(state.credentialSource).toBe('');
    expect(state.runtimeMaterializationMode).toBe('');
    expect(state.maxParallelRuns).toBe('');
    expect(state.cooldownAfter429Seconds).toBe('');
    expect(state.rateLimitPolicy).toBe('');
    expect(state.enabled).toBe(false);
    expect(state.isDefault).toBe(false);
  });
});

describe('backend creation presets', () => {
  it('uses the generated preset contract and omits untouched advanced values', async () => {
    const field = (
      value: unknown,
      editable = true,
      source = 'test_policy',
    ) => ({
      value,
      source,
      editable,
      required: false,
      lock_reason: editable ? null : 'Backend controlled.',
    });
    const preset = {
      version: 'provider-profile-create-v1-test',
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false),
        runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}),
        volume_ref: field(null, false),
        volume_mount_path: field(null, false),
        max_parallel_runs: field(1),
        cooldown_after_429_seconds: field(300),
        rate_limit_policy: field('backoff'),
        enabled: field(false, false),
        is_default: field(false),
        command_behavior: field({ auth_strategy: 'api_key_env' }, false),
        user_tags: field([]),
        priority: field(100),
        clear_env_keys: field(['MINIMAX_API_KEY'], false),
      },
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    };
    const savedProfile: ProviderProfile = {
      profile_id: 'preset-profile',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      credential_source: 'none',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: false,
      is_default: false,
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(
      async (input, init) => {
        const url = String(input);
        if (url.startsWith('/api/v1/provider-profiles/capabilities?') || /\/api\/v1\/provider-profiles\/[^/]+\/capabilities/.test(url)) {
          return { ok: true, json: async () => ({
            version: 'tier-cap-v1-test',
            profile_id: null,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: false },
            tier_constraints: { min_count: 1, max_count: null },
            model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: 'General coding model', status: 'available', recommended: true }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', recommended: false }] },
            effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] },
            diagnostics: [],
          }) } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
          return {
            ok: true,
            json: async () => ({
              version: preset.version,
              runtime_id: preset.runtime_id,
              provider_id: preset.provider_id,
              supported: true,
              authentication_methods: [
                {
                  id: 'api_key',
                  label: 'API key',
                  setup_action: 'api_key',
                  launch_ready_after_setup: true,
                  fields: preset.fields,
                  secret_roles: [],
                  imported_volume: {
                    supported: false,
                    mount_path: null,
                    source: 'test_policy',
                    lock_reason: 'API-key setup does not use a credential volume.',
                  },
                },
              ],
              diagnostics: [],
            }),
          } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
          return {
            ok: true,
            json: async () => preset,
          } as Response;
        }
        if (url === '/api/v1/provider-profiles' && init?.method === 'POST') {
          return {
            ok: true,
            json: async () => savedProfile,
          } as Response;
        }
        throw new Error(`Unexpected fetch: ${url}`);
      },
    );

    renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'preset-profile' },
    });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));

    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    expect(screen.queryByLabelText(/Credential source/)).toBeNull();
    expect(screen.getByLabelText('Preferred profile')).toBeTruthy();
    fireEvent.click(screen.getByLabelText(/Show advanced options/));
    expect(screen.getByText('Credential source: none')).toBeTruthy();
    expect(screen.getByText('Materialization mode: api_key_env')).toBeTruthy();
    expect(screen.queryByLabelText('Enabled')).toBeNull();

    // MoonLadderStudios/MoonMind#4002: guided continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST'),
      ).toBe(true);
    });
    const postCall = fetchSpy.mock.calls.find(([, init]) => init?.method === 'POST');
    const payload = JSON.parse(String((postCall?.[1] as RequestInit).body));
    expect(payload).toMatchObject({
      profile_id: 'preset-profile',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      preset_version: 'provider-profile-create-v1-test',
    });
    for (const omittedField of [
      'credential_source',
      'runtime_materialization_mode',
      'secret_refs',
      'volume_ref',
      'volume_mount_path',
      'max_parallel_runs',
      'cooldown_after_429_seconds',
      'rate_limit_policy',
      'enabled',
      'is_default',
      'command_behavior',
      'tags',
      'priority',
      'clear_env_keys',
    ]) {
      expect(payload).not.toHaveProperty(omittedField);
    }
  });

  it('routes unsupported guided combinations through manual creation', async () => {
    const unsupportedPreset = {
      version: 'provider-profile-create-v1-unsupported',
      supported: false,
      runtime_id: 'codex_cli',
      provider_id: 'openrouter',
      authentication_method: 'api_key',
      fields: {},
      diagnostics: [
        {
          code: 'no_safe_standard_creation_preset',
          severity: 'error',
          message: 'Use the authorized manual profile path.',
          field: null,
          action: 'open_manual_profile',
        },
      ],
      manual_creation_allowed: true,
      required_manual_fields: [
        'credential_source',
        'runtime_materialization_mode',
        'clear_env_keys',
        'command_behavior',
      ],
    };
    const savedProfile: ProviderProfile = {
      profile_id: 'manual-openrouter',
      runtime_id: 'codex_cli',
      provider_id: 'openrouter',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 900,
      rate_limit_policy: 'backoff',
      enabled: false,
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(
      async (input, init) => {
        const url = String(input);
        if (url.startsWith('/api/v1/provider-profiles/capabilities?') || /\/api\/v1\/provider-profiles\/[^/]+\/capabilities/.test(url)) {
          return { ok: true, json: async () => ({
            version: 'tier-cap-v1-test',
            profile_id: null,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: false },
            tier_constraints: { min_count: 1, max_count: null },
            model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: 'General coding model', status: 'available', recommended: true }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', recommended: false }] },
            effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] },
            diagnostics: [],
          }) } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
          return {
            ok: true,
            json: async () => ({
              version: unsupportedPreset.version,
              runtime_id: unsupportedPreset.runtime_id,
              provider_id: unsupportedPreset.provider_id,
              supported: true,
              authentication_methods: [
                {
                  id: 'api_key',
                  label: 'API key',
                  setup_action: 'api_key',
                  launch_ready_after_setup: false,
                  fields: {
                    credential_source: {
                      value: 'secret_ref',
                      source: 'expert_manual',
                      editable: true,
                      lock_reason: 'Expert manual value.',
                    },
                    runtime_materialization_mode: {
                      value: 'api_key_env',
                      source: 'expert_manual',
                      editable: true,
                      lock_reason: 'Expert manual value.',
                    },
                  },
                  secret_roles: [],
                  imported_volume: {
                    supported: false,
                    mount_path: null,
                    source: 'expert_manual',
                    lock_reason: 'Manual profile does not import a volume.',
                  },
                },
              ],
              diagnostics: [],
            }),
          } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
          return {
            ok: true,
            json: async () => unsupportedPreset,
          } as Response;
        }
        if (url === '/api/v1/provider-profiles' && init?.method === 'POST') {
          return {
            ok: true,
            json: async () => savedProfile,
          } as Response;
        }
        throw new Error(`Unexpected fetch: ${url}`);
      },
    );

    renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'manual-openrouter' },
    });
    await chooseHarnessAndProvider('codex_cli', 'openrouter');
    fireEvent.click(await screen.findByLabelText('API key'));

    await screen.findByText('Use the authorized manual profile path.');
    expect((screen.getByLabelText(/Show advanced options/) as HTMLInputElement).checked).toBe(true);
    fireEvent.change(screen.getByLabelText(/Credential source/), {
      target: { value: 'secret_ref' },
    });
    fireEvent.change(screen.getByLabelText(/Materialization mode/), {
      target: { value: 'api_key_env' },
    });
    fireEvent.change(screen.getByLabelText(/Clear env keys/), {
      target: { value: 'OPENAI_API_KEY' },
    });
    fireEvent.change(screen.getByLabelText('Command behavior'), {
      target: { value: '{"auth_strategy":"manual"}' },
    });
    // MoonLadderStudios/MoonMind#4002: explicitly permitted manual creation.
    fireEvent.click(screen.getByRole('button', { name: 'Save disabled profile' }));

    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true);
    });
    const postCall = fetchSpy.mock.calls.find(([, init]) => init?.method === 'POST');
    const payload = JSON.parse(String((postCall?.[1] as RequestInit).body));
    expect(payload).toMatchObject({
      profile_id: 'manual-openrouter',
      runtime_id: 'codex_cli',
      provider_id: 'openrouter',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      clear_env_keys: ['OPENAI_API_KEY'],
      command_behavior: { auth_strategy: 'manual' },
    });
    expect(payload).not.toHaveProperty('authentication_method');
    expect(payload).not.toHaveProperty('preset_version');
    expect(
      screen.queryByRole('dialog', { name: /API key enrollment for manual-openrouter/ }),
    ).toBeNull();
  });

  it('reloads the active preset after a version mismatch', async () => {
    const field = (value: unknown, editable = true) => ({
      value,
      source: 'test_policy',
      editable,
      required: false,
      lock_reason: editable ? null : 'Backend controlled.',
    });
    const makePreset = (version: string, cooldown: number) => ({
      version,
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false),
        runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}),
        volume_ref: field(null, false),
        volume_mount_path: field(null, false),
        max_parallel_runs: field(1),
        cooldown_after_429_seconds: field(cooldown),
        rate_limit_policy: field('backoff'),
        enabled: field(false, false),
        is_default: field(false),
        command_behavior: field({ auth_strategy: 'api_key_env' }, false),
        user_tags: field([]),
        priority: field(100),
        clear_env_keys: field(['MINIMAX_API_KEY'], false),
      },
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    });
    let presetRequests = 0;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(
      async (input, init) => {
        const url = String(input);
        if (url.startsWith('/api/v1/provider-profiles/capabilities?') || /\/api\/v1\/provider-profiles\/[^/]+\/capabilities/.test(url)) {
          return { ok: true, json: async () => ({
            version: 'tier-cap-v1-test',
            profile_id: null,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: false },
            tier_constraints: { min_count: 1, max_count: null },
            model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: 'General coding model', status: 'available', recommended: true }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', recommended: false }] },
            effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] },
            diagnostics: [],
          }) } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
          return {
            ok: true,
            json: async () => ({
              version: 'provider-profile-create-v1-old',
              runtime_id: 'codex_cli',
              provider_id: 'openai',
              supported: true,
              authentication_methods: [
                {
                  id: 'api_key',
                  label: 'API key',
                  setup_action: 'api_key',
                  launch_ready_after_setup: true,
                  fields: makePreset('provider-profile-create-v1-old', 300).fields,
                  secret_roles: [],
                  imported_volume: {
                    supported: false,
                    mount_path: null,
                    source: 'test_policy',
                    lock_reason: 'API-key setup does not use a credential volume.',
                  },
                },
              ],
              diagnostics: [],
            }),
          } as Response;
        }
        if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
          presetRequests += 1;
          return {
            ok: true,
            json: async () =>
              presetRequests === 1
                ? makePreset('provider-profile-create-v1-old', 300)
                : makePreset('provider-profile-create-v1-current', 600),
          } as Response;
        }
        if (url === '/api/v1/provider-profiles' && init?.method === 'POST') {
          return jsonErrorResponse(409, {
            detail: {
              code: 'provider_profile_creation_preset_version_mismatch',
              message: 'The preset changed.',
            },
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      },
    );
    const { onNotice } = renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'stale-preset-profile' },
    });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));

    await screen.findByText(/provider-profile-create-v1-old loaded/);
    // MoonLadderStudios/MoonMind#4002: guided continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await screen.findByText(/provider-profile-create-v1-current loaded/);
    expect(presetRequests).toBe(2);
    expect(onNotice).toHaveBeenCalledWith({
      level: 'error',
      text: 'The creation policy changed. Reloading the current preset for review.',
    });
    expect((screen.getByLabelText(/Show advanced options/) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText(/Cooldown after 429/) as HTMLInputElement).value).toBe('600');
    expect(fetchSpy.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
  });
});

describe('toFormState', () => {
  const minimalProfile: ProviderProfile = {
    profile_id: 'test-profile',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'secret_ref',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
    is_default: false,
  };

  const fullProfile: ProviderProfile = {
    ...minimalProfile,
    provider_label: 'OpenAI Prod',
    default_model: 'gpt-4o',
    default_effort: 'high',
    volume_ref: 'openai-config',
    volume_mount_path: '/root/.openai',
    secret_refs: { OPENAI_API_KEY: 'db://OPENAI_API_KEY' },
    command_behavior: { suppress_default_model_flag: true },
    tags: ['openrouter', 'qwen', 'codex'],
    priority: 200,
    clear_env_keys: ['OPENAI_API_KEY', 'OPENAI_BASE_URL'],
    account_label: 'team-prod',
    is_default: true,
  };

  it('maps a minimal profile with null advanced fields', () => {
    const state = toFormState(minimalProfile);

    expect(state.commandBehavior).toBe('{}');
    expect(state.tagsText).toBe('');
    expect(state.priority).toBe('');
    expect(state.clearEnvKeysText).toBe('');
    expect(state.accountLabel).toBe('');
    expect(state.isDefault).toBe(false);
  });

  it('maps a full profile with advanced fields', () => {
    const state = toFormState(fullProfile);

    expect(state.commandBehavior).toBe(
      JSON.stringify({ suppress_default_model_flag: true }, null, 2),
    );
    expect(state.tagsText).toBe('openrouter, qwen, codex');
    expect(state.priority).toBe('200');
    expect(state.clearEnvKeysText).toBe('OPENAI_API_KEY\nOPENAI_BASE_URL');
    expect(state.accountLabel).toBe('team-prod');
    expect(state.defaultEffort).toBe('high');
    expect(state.isDefault).toBe(true);
  });

  it('maps legacy fields correctly', () => {
    const state = toFormState(fullProfile);

    expect(state.profileId).toBe('test-profile');
    expect(state.runtimeId).toBe('codex_cli');
    expect(state.providerId).toBe('openai');
    expect(state.providerLabel).toBe('OpenAI Prod');
    expect(state.defaultModel).toBe('gpt-4o');
    expect(state.defaultEffort).toBe('high');
    expect(state.secretRefsText).toBe(
      JSON.stringify({ OPENAI_API_KEY: 'db://OPENAI_API_KEY' }, null, 2),
    );
    expect(state.maxParallelRuns).toBe('1');
    expect(state.cooldownAfter429Seconds).toBe('300');
    expect(state.rateLimitPolicy).toBe('backoff');
    expect(state.enabled).toBe(true);
    expect(state.isDefault).toBe(true);
  });

  it('handles null/undefined optional string fields', () => {
    const profileWithNulls: ProviderProfile = {
      ...minimalProfile,
      provider_label: null,
      default_model: null,
      default_effort: null,
      volume_ref: null,
      volume_mount_path: null,
    };

    const state = toFormState(profileWithNulls);

    expect(state.providerLabel).toBe('');
    expect(state.defaultModel).toBe('');
    expect(state.defaultEffort).toBe('');
    expect(state.volumeRef).toBe('');
    expect(state.volumeMountPath).toBe('');
  });
});

describe('provider profile tier mapping display', () => {
  it('MM-1173 renders tier number, label, model, and effort in Settings', () => {
    renderProviderProfilesManager([
      {
        profile_id: 'codex_openai_api',
        runtime_id: 'codex_cli',
        provider_id: 'openai',
        credential_source: 'secret_ref',
        runtime_materialization_mode: 'api_key_env',
        secret_refs: {},
        max_parallel_runs: 1,
        cooldown_after_429_seconds: 300,
        rate_limit_policy: 'backoff',
        enabled: true,
        is_default: true,
        model_tiers: [
          { label: 'Plan and verify', model: 'gpt-5.5', effort: 'medium' },
          { label: 'Implementation', model: 'gpt-5.5', effort: 'xhigh' },
        ],
        default_model_tier: 1,
      },
    ]);

    const mapping = screen.getByLabelText('codex_openai_api model tier mapping');
    expect(mapping.textContent).toContain(
      'Tier 1 default · Plan and verify · gpt-5.5 · medium',
    );
    expect(mapping.textContent).toContain(
      'Tier 2 · Implementation · gpt-5.5 · xhigh',
    );
  });
});

describe('parseCommandBehavior', () => {
  it('returns null for empty or blank input', () => {
    expect(parseCommandBehavior('')).toBe(null);
    expect(parseCommandBehavior('   ')).toBe(null);
  });

  it('returns null for empty object literal', () => {
    expect(parseCommandBehavior('{}')).toBe(null);
    expect(parseCommandBehavior('  {}  ')).toBe(null);
  });

  it('parses a valid object', () => {
    const result = parseCommandBehavior('{"suppress_default_model_flag": true}');
    expect(result).toEqual({ suppress_default_model_flag: true });
  });

  it('throws on invalid JSON', () => {
    expect(() => parseCommandBehavior('{bad json')).toThrow('Command behavior must be valid JSON.');
  });

  it('throws on non-object values (array)', () => {
    expect(() => parseCommandBehavior('[1, 2, 3]')).toThrow('Command behavior must be a JSON object.');
  });

  it('throws on non-object values (string)', () => {
    expect(() => parseCommandBehavior('"just a string"')).toThrow('Command behavior must be a JSON object.');
  });

  it('throws on non-object values (null)', () => {
    expect(() => parseCommandBehavior('null')).toThrow('Command behavior must be a JSON object.');
  });
});

describe('parseTags', () => {
  it('returns null for empty input', () => {
    expect(parseTags('')).toBe(null);
    expect(parseTags('   ')).toBe(null);
  });

  it('splits comma-separated values', () => {
    expect(parseTags('openrouter, qwen, codex')).toEqual(['openrouter', 'qwen', 'codex']);
  });

  it('filters blank entries', () => {
    expect(parseTags('openrouter, , codex')).toEqual(['openrouter', 'codex']);
  });
});

describe('parsePriority', () => {
  it('returns null for empty input', () => {
    expect(parsePriority('')).toBe(null);
    expect(parsePriority('   ')).toBe(null);
  });

  it('parses valid numbers', () => {
    expect(parsePriority('100')).toBe(100);
    expect(parsePriority('0')).toBe(0);
    expect(parsePriority('-5')).toBe(-5);
  });

  it('throws on invalid input', () => {
    expect(() => parsePriority('abc')).toThrow('Priority must be a valid number.');
    expect(() => parsePriority('NaN')).toThrow('Priority must be a valid number.');
  });

  it('throws on Infinity', () => {
    expect(() => parsePriority('Infinity')).toThrow('Priority must be a valid number.');
  });
});

describe('parseClearEnvKeys', () => {
  it('returns null for empty input', () => {
    expect(parseClearEnvKeys('')).toBe(null);
    expect(parseClearEnvKeys('   ')).toBe(null);
  });

  it('splits newline-separated values', () => {
    expect(parseClearEnvKeys('OPENAI_API_KEY\nOPENAI_BASE_URL')).toEqual(['OPENAI_API_KEY', 'OPENAI_BASE_URL']);
  });

  it('filters blank lines', () => {
    expect(parseClearEnvKeys('OPENAI_API_KEY\n\nOPENAI_BASE_URL')).toEqual(['OPENAI_API_KEY', 'OPENAI_BASE_URL']);
  });
});

describe('ProviderProfilesManager form controls', () => {
  const profile: ProviderProfile = {
    profile_id: 'codex-default',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'secret_ref',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: { OPENAI_API_KEY: 'db://OPENAI_API_KEY' },
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
    is_default: true,
    auth_state: 'connected',
    disabled_reason: null,
  };

  const codexOauthProfile: ProviderProfile = {
    ...profile,
    profile_id: 'codex-oauth',
    credential_source: 'oauth_volume',
    runtime_materialization_mode: 'oauth_home',
    secret_refs: {},
    volume_ref: 'codex_auth_volume',
    volume_mount_path: '/home/app/.codex',
    account_label: 'Codex account',
  };

  const codexApiKeySetupProfile: ProviderProfile = {
    ...profile,
    profile_id: 'codex-openai-api-key',
    credential_source: 'none',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    enabled: false,
    is_default: false,
    auth_state: 'not_configured',
    disabled_reason: 'missing_credentials',
    command_behavior: {
      auth_strategy: 'api_key_env',
      auth_state: 'not_configured',
      auth_actions: ['use_api_key'],
      auth_status_label: 'OpenAI credentials not connected',
    },
  };

  const claudeCredentialProfile: ProviderProfile = {
    ...profile,
    profile_id: 'claude-anthropic',
    runtime_id: 'claude_code',
    provider_id: 'anthropic',
    credential_source: 'oauth_volume',
    runtime_materialization_mode: 'oauth_home',
    secret_refs: {},
    volume_ref: 'claude_auth_volume',
    volume_mount_path: '/home/app/.claude',
    account_label: 'Claude Anthropic OAuth',
    enabled: false,
    auth_state: 'not_configured',
    disabled_reason: 'missing_credentials',
    command_behavior: {
      auth_strategy: 'claude_credential_methods',
      auth_state: 'not_connected',
      auth_actions: ['connect_oauth', 'use_api_key'],
      auth_status_label: 'Claude credentials not connected',
    },
  };

  const connectedClaudeCredentialProfile: ProviderProfile = {
    ...claudeCredentialProfile,
    profile_id: 'claude-anthropic-connected',
    enabled: true,
    auth_state: 'connected',
    disabled_reason: null,
    command_behavior: {
      auth_strategy: 'claude_credential_methods',
      auth_state: 'connected',
      auth_actions: ['connect_oauth', 'use_api_key', 'validate_oauth', 'disconnect_oauth'],
      auth_status_label: 'Claude OAuth ready',
    },
  };

  const readyClaudeCredentialProfile: ProviderProfile = {
    ...connectedClaudeCredentialProfile,
    profile_id: 'claude-anthropic-ready',
    command_behavior: {
      auth_strategy: 'claude_credential_methods',
      auth_state: 'connected',
      auth_actions: ['connect_oauth', 'use_api_key', 'validate_oauth', 'disconnect_oauth'],
      auth_status_label: 'Claude OAuth ready',
      auth_readiness: {
        connected: true,
        last_validated_at: '2026-04-22T08:30:00Z',
        failure_reason: 'Previous token sk-ant-secret should be hidden',
        backing_secret_exists: true,
        launch_ready: true,
      },
    },
  };

  const profileWithReadiness: ProviderProfile = {
    ...profile,
    profile_id: 'codex-diagnostic',
    provider_label: 'OpenAI Team',
    default_model: 'gpt-5.4',
    secret_refs: {
      provider_api_key: 'db://openai-team-key',
    },
    max_parallel_runs: 3,
    cooldown_after_429_seconds: 120,
    tags: ['team', 'fast'],
    priority: 250,
    readiness: {
      status: 'blocked',
      launch_ready: false,
      summary: 'Provider profile has launch blockers.',
      checks: [
        {
          id: 'secret_refs',
          label: 'SecretRef bindings',
          status: 'error',
          message: 'provider_api_key points at missing managed secret db://openai-team-key',
        },
        {
          id: 'provider_validation',
          label: 'Provider validation',
          status: 'error',
          message: 'Validation failed for token=[REDACTED]',
        },
      ],
    },
  };

  it('keeps raw SecretRef JSON out of standard creation and resets form values', () => {
    renderProviderProfilesManager();

    expect(screen.queryByLabelText('Secret refs (JSON object of string refs)')).toBeNull();

    const profileId = screen.getByLabelText(/Profile ID/) as HTMLInputElement;
    fireEvent.change(profileId, { target: { value: 'draft-profile' } });
    expect(profileId.value).toBe('draft-profile');

    fireEvent.click(screen.getByRole('button', { name: 'Reset form' }));
    expect(profileId.value).toBe('');
    expect(screen.queryByRole('button', { name: 'Cancel edit' })).toBeNull();
  });

  it('uses one cancel action while editing', () => {
    renderProviderProfilesManager([profile]);

    fireEvent.click(profileAction('Edit'));

    expect(screen.getAllByRole('button', { name: 'Cancel edit' })).toHaveLength(1);
    expect(screen.queryByRole('button', { name: 'Reset form' })).toBeNull();
  });

  it('renders Codex OAuth concurrency as a fixed exclusive capacity', () => {
    renderProviderProfilesManager([{ ...codexOauthProfile, max_parallel_runs: 7 }]);

    fireEvent.click(profileAction('Edit'));

    const maxParallelRuns = screen.getByLabelText(/Max parallel runs/) as HTMLInputElement;
    expect(maxParallelRuns.disabled).toBe(true);
    expect(maxParallelRuns.value).toBe('1');
    expect(
      screen.getByText(
        'Fixed at 1 because the Codex OAuth home is an exclusive mutable identity.',
      ),
    ).toBeTruthy();
  });

  it('exposes table cell labels for the mobile provider profile card layout', () => {
    renderProviderProfilesManager([profile]);

    const table = screen.getByRole('table');
    expect(table.classList.contains('provider-profiles-table')).toBe(true);
    expect(table.closest('.provider-profiles-table-wrap')).not.toBeNull();

    const profileRow = table.querySelector('tbody tr');
    const labels = Array.from(profileRow?.querySelectorAll('td') ?? []).map((cell) =>
      cell.getAttribute('data-label'),
    );
    expect(labels).toEqual(['Profile', 'Weekly usage', 'Status', 'Actions']);
    expect(screen.getByRole('columnheader', { name: 'Profile' }).getAttribute('id')).toBe(
      'provider-profile-header-profile',
    );
    expect(profileRow?.querySelector('td[data-label="Profile"]')?.getAttribute('headers')).toBe(
      'provider-profile-header-profile',
    );
    // The profile's summary line names the agent implementation and keeps the
    // stable runtime code available without presenting it as the label.
    const harness = profileRow?.querySelector('[data-profile-harness]');
    expect(harness?.textContent).toBe('Codex CLI');
    expect(harness?.getAttribute('title')).toBe('codex_cli');
  });

  it('sends Harness default changes when updating an edited profile', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ ...profile, profile_id: 'codex-secondary', is_default: true }),
    } as Response);
    const secondaryProfile: ProviderProfile = {
      ...profile,
      profile_id: 'codex-secondary',
      is_default: false,
    };

    renderProviderProfilesManagerWithQuery([profile, secondaryProfile]);

    fireEvent.click(profileAction('Edit', 'codex-secondary'));
    const runtimeDefaultCheckbox = screen.getByLabelText('Preferred profile') as HTMLInputElement;
    expect(runtimeDefaultCheckbox.checked).toBe(false);

    fireEvent.click(runtimeDefaultCheckbox);
    const submitButton = screen.getByRole('button', { name: 'Update provider profile' });
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/codex-secondary',
        expect.objectContaining({
          method: 'PATCH',
        }),
      );
    });

    const fetchCall = fetchSpy.mock.calls.find((call) => { const init = call[1] as RequestInit | undefined; return String(call[0]).includes('/api/v1/provider-profiles/codex-secondary') && init?.method === 'PATCH'; });
    if (!fetchCall) {
      throw new Error('Expected provider profile update request');
    }
    const [, requestInit] = fetchCall;
    const payload = JSON.parse(String((requestInit as RequestInit).body));
    expect(payload.is_default).toBe(true);

    await waitFor(() => {
      const rows = screen.getAllByRole('row');
      expect(rows[1]?.textContent).not.toContain('Preferred for Codex CLI');
      expect(rows[2]?.textContent).toContain('Preferred for Codex CLI');
    });
  });

  it('sends tier effort changes when updating an edited profile (MoonLadderStudios/MoonMind#3348)', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/capabilities')) {
        return { ok: true, json: async () => ({ version: 'tier-cap-v1-test', profile_id: profile.profile_id, runtime_id: profile.runtime_id, provider_id: profile.provider_id, evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false }, tier_constraints: { min_count: 1, max_count: null }, model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available' }] }, effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] }, diagnostics: [] }) } as Response;
      }
      return { ok: true, json: async () => ({ ...profile, model_tiers: [{ label: null, model: null, effort: 'high', parameters: {}, annotations: {} }], default_model_tier: 1 }) } as Response;
    });

    renderProviderProfilesManager([profile]);

    fireEvent.click(profileAction('Edit'));
    const effortSelect = screen.getByLabelText('Tier 1 effort') as HTMLSelectElement;
    expect(effortSelect.value).toBe('__runtime_default__');

    fireEvent.change(effortSelect, { target: { value: 'high' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/codex-default',
        expect.objectContaining({
          method: 'PATCH',
        }),
      );
    });

    const tierSaveCall = fetchSpy.mock.calls.find((call) => { const init = call[1] as RequestInit | undefined; return String(call[0]).includes('/api/v1/provider-profiles/codex-default') && (init?.method === 'PATCH'); });
    const [, requestInit] = tierSaveCall ?? [];
    const payload = JSON.parse(String((requestInit as RequestInit)?.body ?? '{}'));
    expect(payload.model_tiers).toEqual([{ label: null, model: null, effort: 'high', parameters: {}, annotations: {} }]);
    expect(payload.default_model_tier).toBe(1);
    expect(payload).not.toHaveProperty('default_model');
    expect(payload).not.toHaveProperty('default_effort');
  });

  it('preserves cached model choices and backend-authorized custom entry during refresh', async () => {
    const staleCapabilities = { version: 'tier-cap-v1-stale', profile_id: profile.profile_id, runtime_id: profile.runtime_id, provider_id: profile.provider_id, evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: true }, tier_constraints: { min_count: 1, max_count: null }, model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available' }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', compatible_models: null }] }, effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }] }, diagnostics: [] };
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/capabilities')) {
        return { ok: true, json: async () => staleCapabilities } as Response;
      }
      return { ok: true, json: async () => ({ ...profile }) } as Response;
    });
    const staleProfile: ProviderProfile = {
      ...profile,
      model_tiers: [{ label: null, model: 'gpt-4o', effort: null, parameters: {}, annotations: {} }],
      default_model_tier: 1,
    };

    renderProviderProfilesManager([staleProfile]);
    fireEvent.click(profileAction('Edit'));

    await screen.findByText(/Model discovery is refreshing/);
    const modelSelect = screen.getByLabelText('Tier 1 model') as HTMLSelectElement;
    expect(modelSelect.value).toBe('gpt-4o');
    const options = within(modelSelect).getAllByRole('option') as HTMLOptionElement[];
    const byValue = new Map(options.map((o) => [o.value, o]));
    expect(byValue.get('__runtime_default__')?.disabled).toBe(false);
    expect(byValue.get('gpt-5.5')?.disabled).toBe(false);
    expect(byValue.get('gpt-4o')?.disabled).toBe(false);
    expect(within(modelSelect).getByRole('option', { name: 'Custom value…' })).toBeTruthy();
    fireEvent.change(modelSelect, { target: { value: '__custom__' } });
    const customInput = screen.getByLabelText('Tier 1 custom model') as HTMLInputElement;
    expect(customInput.disabled).toBe(false);
    fireEvent.change(customInput, { target: { value: 'opencode-go/manual-model' } });
    expect(customInput.value).toBe('opencode-go/manual-model');
  });

  it('offers a custom model entry when the backend allows custom models', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/capabilities')) {
        return { ok: true, json: async () => ({ version: 'tier-cap-v1-test', profile_id: profile.profile_id, runtime_id: profile.runtime_id, provider_id: profile.provider_id, evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false }, tier_constraints: { min_count: 1, max_count: null }, model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available' }] }, effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }] }, diagnostics: [] }) } as Response;
      }
      return { ok: true, json: async () => ({ ...profile, model_tiers: [{ label: null, model: null, effort: null, parameters: {}, annotations: {} }], default_model_tier: 1 }) } as Response;
    });

    renderProviderProfilesManager([profile]);
    fireEvent.click(profileAction('Edit'));

    const modelSelect = await screen.findByLabelText('Tier 1 model') as HTMLSelectElement;
    // Model discovery is non-blocking, so the select renders before the backend's
    // allow_custom policy arrives. Wait for the authorized option, not just the select.
    await within(modelSelect).findByRole('option', { name: 'Custom value…' });
    fireEvent.change(modelSelect, { target: { value: '__custom__' } });
    const customInput = screen.getByLabelText('Tier 1 custom model') as HTMLInputElement;
    fireEvent.change(customInput, { target: { value: 'my-custom-model' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/codex-default',
        expect.objectContaining({ method: 'PATCH' }),
      );
    });
    const patchCall = fetchSpy.mock.calls.find((call) => { const init = call[1] as RequestInit | undefined; return String(call[0]).includes('/api/v1/provider-profiles/codex-default') && (init?.method === 'PATCH'); });
    const [, requestInit] = patchCall ?? [];
    const payload = JSON.parse(String((requestInit as RequestInit)?.body ?? '{}'));
    expect(payload.model_tiers).toEqual([{ label: null, model: 'my-custom-model', effort: null, parameters: {}, annotations: {} }]);
  });

  describe('model family tiers', () => {
    const familyTiers = [
      { label: 'Fable', family: 'fable', model_mode: 'automatic' as const, model: null, effort: 'medium', parameters: {}, annotations: {} },
      { label: 'Opus', family: 'opus', model_mode: 'automatic' as const, model: null, effort: 'medium', parameters: {}, annotations: {} },
      { label: 'Sonnet', family: 'sonnet', model_mode: 'pinned' as const, model: 'claude-sonnet-5', effort: 'medium', parameters: {}, annotations: {} },
    ];
    const claudeProfile: ProviderProfile = {
      ...profile,
      profile_id: 'claude-family',
      runtime_id: 'claude_code',
      provider_id: 'anthropic',
      model_tiers: familyTiers,
      default_model_tier: 2,
    };
    const familyCapabilities = {
      version: 'tier-cap-v1-family',
      profile_id: 'claude-family',
      runtime_id: 'claude_code',
      provider_id: 'anthropic',
      evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false },
      tier_constraints: { min_count: 1, max_count: null },
      model: {
        runtime_default: 'claude-opus-4-8',
        allow_custom: true,
        options: [
          { value: 'claude-opus-5', label: 'claude-opus-5', description: null, status: 'available', family: 'opus' },
          { value: 'claude-opus-5-5', label: 'claude-opus-5-5', description: null, status: 'available', family: 'opus' },
          { value: 'claude-sonnet-5', label: 'claude-sonnet-5', description: null, status: 'available', family: 'sonnet' },
        ],
      },
      effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }] },
      families: [
        { value: 'fable', label: 'Fable', resolved_model: null, status: 'unavailable', source: 'profile_catalog', reason: 'No eligible Fable release is available for this profile.' },
        { value: 'opus', label: 'Opus', resolved_model: 'claude-opus-5-5', status: 'resolved', source: 'profile_catalog', reason: null },
        { value: 'sonnet', label: 'Sonnet', resolved_model: 'claude-sonnet-5', status: 'resolved', source: 'profile_catalog', reason: null },
      ],
      tiers: [
        { index: 1, family: 'fable', model_mode: 'automatic', model: null, status: 'unavailable', source: 'profile_catalog', reason: 'No eligible Fable release is available for this profile.' },
        { index: 2, family: 'opus', model_mode: 'automatic', model: 'claude-opus-5-5', status: 'resolved', source: 'profile_catalog', reason: null },
        { index: 3, family: 'sonnet', model_mode: 'pinned', model: 'claude-sonnet-5', status: 'available', source: 'profile_pin', reason: null },
      ],
      recommended_policy: null,
      diagnostics: [],
    };

    function mockFamilyFetch() {
      return vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
        const url = String(input);
        if (url.includes('/capabilities')) {
          // The editor renders before tier capabilities arrive, as on a slow runner.
          await new Promise((resolve) => setTimeout(resolve, 50));
          return { ok: true, json: async () => familyCapabilities } as Response;
        }
        return { ok: true, json: async () => ({ ...claudeProfile }) } as Response;
      });
    }

    // Wait for the catalog-derived state; the tier rows alone render before it.
    async function editFamilyProfile() {
      renderProviderProfilesManager([claudeProfile]);
      fireEvent.click(profileAction('Edit'));
      await waitFor(() => {
        expect(screen.getByLabelText('Tier 2 model mode').textContent).toContain('currently claude-opus-5-5');
      });
    }

    async function savedTierPayload(fetchSpy: ReturnType<typeof mockFamilyFetch>) {
      fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
      await waitFor(() => {
        expect(fetchSpy.mock.calls.some(([url, init]) => String(url).includes('/api/v1/provider-profiles/claude-family') && (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true);
      });
      const call = fetchSpy.mock.calls.find(([url, init]) => String(url).includes('/api/v1/provider-profiles/claude-family') && (init as RequestInit | undefined)?.method === 'PATCH');
      return JSON.parse(String((call?.[1] as RequestInit).body)).model_tiers;
    }

    it('labels automatic, pinned, and unavailable family tiers accessibly', async () => {
      mockFamilyFetch();
      await editFamilyProfile();

      expect(screen.getByLabelText('Tier 2 model mode').textContent).toContain('Opus — Latest automatically · currently claude-opus-5-5');
      expect(screen.getByLabelText('Tier 1 model mode').textContent).toContain('Fable — Latest automatically · unavailable for this profile');
      expect(screen.getByText('No eligible Fable release is available for this profile.')).toBeTruthy();
      expect(screen.getByLabelText('Tier 3 model mode').textContent).toContain('Sonnet — Pinned to claude-sonnet-5');
      const opusModel = screen.getByLabelText('Tier 2 model') as HTMLSelectElement;
      expect(opusModel.value).toBe('__automatic__');
      expect(opusModel.selectedOptions[0]?.textContent).toBe('Latest automatically · currently claude-opus-5-5');
    });

    it('keeps every tier mode when only effort changes', async () => {
      const fetchSpy = mockFamilyFetch();
      await editFamilyProfile();

      fireEvent.change(screen.getByLabelText('Tier 2 effort'), { target: { value: 'high' } });
      const tiers = await savedTierPayload(fetchSpy);

      expect(tiers.map((tier: { model_mode: string }) => tier.model_mode)).toEqual(['automatic', 'automatic', 'pinned']);
      expect(tiers[1]).toEqual({ label: 'Opus', family: 'opus', model_mode: 'automatic', model: null, effort: 'high', parameters: {}, annotations: {} });
      expect(tiers[2].model).toBe('claude-sonnet-5');
    });

    it('pins a concrete version, including the current one, and restores automatic only on request', async () => {
      const fetchSpy = mockFamilyFetch();
      await editFamilyProfile();

      const tier2Model = screen.getByLabelText('Tier 2 model') as HTMLSelectElement;
      await within(tier2Model).findByRole('option', { name: 'claude-opus-5-5' });
      fireEvent.change(tier2Model, { target: { value: 'claude-opus-5-5' } });
      expect(screen.getByLabelText('Tier 2 model mode').textContent).toContain('Opus — Pinned to claude-opus-5-5');
      fireEvent.click(screen.getByRole('button', { name: 'Use latest automatically for Tier 3' }));
      expect(screen.getByLabelText('Tier 3 model mode').textContent).toContain('Sonnet — Latest automatically · currently claude-sonnet-5');

      const tiers = await savedTierPayload(fetchSpy);
      expect(tiers[1]).toMatchObject({ family: 'opus', model_mode: 'pinned', model: 'claude-opus-5-5' });
      expect(tiers[2]).toMatchObject({ family: 'sonnet', model_mode: 'automatic', model: null });
      expect(tiers[0]).toMatchObject({ family: 'fable', model_mode: 'automatic', model: null });
    });

    it('duplicates a family tier with its mode', async () => {
      const fetchSpy = mockFamilyFetch();
      await editFamilyProfile();

      fireEvent.click(screen.getByRole('button', { name: 'Duplicate Tier 3 as new last tier' }));
      const tiers = await savedTierPayload(fetchSpy);

      expect(tiers).toHaveLength(4);
      expect(tiers[3]).toMatchObject({ family: 'sonnet', model_mode: 'pinned', model: 'claude-sonnet-5' });
    });

    it('adopts the automatic family defaults on an existing profile only on request', async () => {
      const legacyTiers = [
        { label: 'Opus 4.8', model: 'claude-opus-4-8', effort: 'high', parameters: {}, annotations: {} },
      ];
      const recommended = {
        default_model_tier: 2,
        model_tiers: ['fable', 'opus', 'sonnet', 'haiku'].map((family) => ({
          label: family[0]!.toUpperCase() + family.slice(1),
          family,
          model_mode: 'automatic' as const,
          model: null,
          effort: 'medium',
          parameters: {},
          annotations: {},
        })),
      };
      const legacyProfile: ProviderProfile = {
        ...claudeProfile,
        model_tiers: legacyTiers,
        default_model_tier: 1,
        is_default: true,
      };
      const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
        const url = String(input);
        if (url.includes('/capabilities')) {
          return { ok: true, json: async () => ({ ...familyCapabilities, tiers: [], recommended_policy: recommended }) } as Response;
        }
        return { ok: true, json: async () => ({ ...legacyProfile }) } as Response;
      });
      renderProviderProfilesManager([legacyProfile]);
      fireEvent.click(profileAction('Edit'));

      const adopt = await screen.findByRole('button', { name: 'Use automatic family defaults' });
      // Opening the editor never replaces an ambiguous explicit legacy tier.
      expect(screen.getAllByRole('listitem').filter((item) => item.hasAttribute('data-tier-client-id'))).toHaveLength(1);

      fireEvent.click(adopt);
      expect(await screen.findByText('Tiers replaced with 4 automatic family tiers. Save to keep them.')).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Use automatic family defaults' })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
      await waitFor(() => {
        expect(fetchSpy.mock.calls.some(([url, init]) => String(url).includes('/api/v1/provider-profiles/claude-family') && (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true);
      });
      const call = fetchSpy.mock.calls.find(([url, init]) => String(url).includes('/api/v1/provider-profiles/claude-family') && (init as RequestInit | undefined)?.method === 'PATCH');
      const body = JSON.parse(String((call?.[1] as RequestInit).body));
      expect(body.default_model_tier).toBe(2);
      expect(body.model_tiers.map((tier: { family: string; model_mode: string; model: string | null; effort: string }) => [tier.family, tier.model_mode, tier.model, tier.effort])).toEqual([
        ['fable', 'automatic', null, 'medium'],
        ['opus', 'automatic', null, 'medium'],
        ['sonnet', 'automatic', null, 'medium'],
        ['haiku', 'automatic', null, 'medium'],
      ]);
      // Adopting tiers is not a credential or default-profile edit.
      if ('secret_refs' in body) expect(body.secret_refs).toEqual(legacyProfile.secret_refs ?? {});
      if ('is_default' in body) expect(body.is_default).toBe(true);
      expect(body).not.toHaveProperty('enabled', false);
    });

  });

  it('requires a backend-supported authentication method before creation', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        version: 'provider-profile-creation-v1',
        runtime_id: 'unknown-runtime',
        provider_id: 'unknown-provider',
        supported: false,
        authentication_methods: [],
        diagnostics: ['No validated creation preset exists for this Harness and provider.'],
      }),
    } as Response);
    const { onNotice } = renderProviderProfilesManager();

    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'codex-default' },
    });
    // A projected pair whose capability lookup reports no supported method.
    await chooseHarnessAndProvider('codex_cli', 'openrouter');
    await screen.findByText('No validated creation preset exists for this Harness and provider.');
    // MoonLadderStudios/MoonMind#4002: missing valid choices disable the
    // action with the specific reason instead of submitting.
    const action = screen.getByRole('button', { name: 'Create profile' });
    expect((action as HTMLButtonElement).disabled).toBe(true);
    expect(
      screen.getByText('Choose a supported authentication method to continue.'),
    ).toBeTruthy();
    fireEvent.click(action);

    expect(onNotice).not.toHaveBeenCalled();
    expect(fetchSpy.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(0);
  });

  it('names the Harness when an unsupported pair arrives without a diagnostic', async () => {
    vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        version: 'provider-profile-creation-v1',
        runtime_id: 'unknown-runtime',
        provider_id: 'unknown-provider',
        supported: false,
        authentication_methods: [],
        diagnostics: [],
      }),
    } as Response);
    renderProviderProfilesManager();

    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'codex-default' },
    });
    await chooseHarnessAndProvider('codex_cli', 'openrouter');
    await screen.findByText('No validated creation preset exists for this Harness and provider.');
  });

  it('starts a Codex OAuth session from the profile OAuth action', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        session_id: 'oas_settings_auth',
        runtime_id: 'codex_cli',
        profile_id: 'codex-oauth',
        status: 'pending',
        session_transport: 'moonmind_pty_ws',
      }),
    } as Response);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([codexOauthProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/oauth-sessions',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    const [, requestInit] = fetchSpy.mock.calls[0] ?? [];
    const payload = JSON.parse(String((requestInit as RequestInit).body));
    expect(payload).toMatchObject({
      runtime_id: 'codex_cli',
      profile_id: 'codex-oauth',
      volume_ref: 'codex_auth_volume',
      volume_mount_path: '/home/app/.codex',
      account_label: 'Codex account',
    });
    expect(openSpy).toHaveBeenCalledWith(
      '/oauth-terminal?session_id=oas_settings_auth',
      '_blank',
      'noopener,noreferrer',
    );
    expect(await screen.findByText('OAuth: Pending')).toBeTruthy();
  });

  it('shows a Tmate OAuth modal instead of opening the xterm terminal', async () => {
    vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        session_id: 'oas_settings_tmate',
        runtime_id: 'codex_cli',
        profile_id: 'codex-oauth',
        status: 'awaiting_user',
        terminal_session_id: 'https://tmate.io/t/oas_settings_tmate',
        terminal_bridge_id: 'ssh tmate.io/t/oas_settings_tmate',
        session_transport: 'tmate',
      }),
    } as Response);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([codexOauthProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    const dialog = await screen.findByRole('dialog', {
      name: 'Tmate OAuth session',
    });
    expect(dialog.textContent).toContain('https://tmate.io/t/oas_settings_tmate');
    expect(dialog.textContent).toContain('ssh tmate.io/t/oas_settings_tmate');
    expect(screen.getByRole('link', { name: 'Open Tmate' }).getAttribute('href')).toBe(
      'https://tmate.io/t/oas_settings_tmate',
    );
    expect(openSpy).not.toHaveBeenCalled();
  });

  // MoonLadderStudios/MoonMind#4559: long unbroken session identifiers must
  // stay inside the narrow-viewport dialog instead of forcing it wider.
  it('keeps a long tmate session identifier inside the dialog bounds', async () => {
    const longSessionId = 'oas_settings_tmate_with_a_very_long_unbroken_identifier_for_mobile';
    vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        session_id: longSessionId,
        runtime_id: 'codex_cli',
        profile_id: 'codex-oauth',
        status: 'awaiting_user',
        terminal_session_id: 'https://tmate.io/t/oas_settings_tmate',
        terminal_bridge_id: 'ssh tmate.io/t/oas_settings_tmate',
        session_transport: 'tmate',
      }),
    } as Response);
    vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([codexOauthProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    const dialog = await screen.findByRole('dialog', {
      name: 'Tmate OAuth session',
    });
    const sessionValue = within(dialog).getByText(longSessionId);
    expect(sessionValue.className).toContain('break-all');
  });

  it('updates the Tmate OAuth modal when terminal refs arrive from polling', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          session_id: 'oas_settings_tmate_poll',
          runtime_id: 'codex_cli',
          profile_id: 'codex-oauth',
          status: 'awaiting_user',
          terminal_session_id: null,
          terminal_bridge_id: null,
          session_transport: 'tmate',
        }),
      } as Response)
      .mockResolvedValue({
        ok: true,
        json: async () => ({
          session_id: 'oas_settings_tmate_poll',
          runtime_id: 'codex_cli',
          profile_id: 'codex-oauth',
          status: 'awaiting_user',
          terminal_session_id: 'https://tmate.io/t/oas_settings_tmate_poll',
          terminal_bridge_id: 'ssh tmate.io/t/oas_settings_tmate_poll',
          session_transport: 'tmate',
        }),
      } as Response);
    vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([codexOauthProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    const dialog = await screen.findByRole('dialog', {
      name: 'Tmate OAuth session',
    });
    expect(dialog.textContent).not.toContain('https://tmate.io/t/oas_settings_tmate_poll');

    await waitFor(
      () => {
        expect(fetchSpy).toHaveBeenCalledWith(
          '/api/v1/oauth-sessions/oas_settings_tmate_poll',
          expect.objectContaining({ headers: { Accept: 'application/json' } }),
        );
        expect(screen.getByRole('link', { name: 'Open Tmate' }).getAttribute('href')).toBe(
          'https://tmate.io/t/oas_settings_tmate_poll',
        );
      },
      { timeout: 7000 },
    );
    expect(dialog.textContent).toContain('ssh tmate.io/t/oas_settings_tmate_poll');
  }, 10000);

  it('supports OAuth finalize without offering reconnect after success', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          session_id: 'oas_settings_finalize',
          runtime_id: 'codex_cli',
          profile_id: 'codex-oauth',
          status: 'awaiting_user',
          session_transport: 'moonmind_pty_ws',
        }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ status: 'succeeded' }),
      } as Response);
    vi.spyOn(window, 'open').mockReturnValue(null);
    const { queryClient } = renderProviderProfilesManager([codexOauthProfile]);
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    expect(await screen.findByText('OAuth: Awaiting User')).toBeTruthy();
    fireEvent.click(profileAction('Finalize', 'codex-oauth'));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/oauth-sessions/oas_settings_finalize/finalize',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    expect(await screen.findByText('OAuth: Succeeded')).toBeTruthy();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: PROVIDER_PROFILE_QUERY_KEY });
    expect(queryProfileAction('Retry', 'codex-oauth')).toBeNull();
  });

  it('refreshes provider profiles when an OAuth terminal finalizes in another tab', async () => {
    const { queryClient } = renderProviderProfilesManagerWithQuery([codexOauthProfile]);
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');

    const storageEvent = new Event('storage');
    Object.defineProperty(storageEvent, 'key', {
      value: 'moonmind:provider-profile-updated',
    });
    Object.defineProperty(storageEvent, 'newValue', {
      value: JSON.stringify({
        profileId: 'codex-oauth',
        sessionId: 'oas_terminal_finalize',
      }),
    });
    window.dispatchEvent(storageEvent);

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: PROVIDER_PROFILE_QUERY_KEY });
    });
  });

  it('supports OAuth retry actions for failed Settings sessions', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          session_id: 'oas_settings_failed',
          runtime_id: 'codex_cli',
          profile_id: 'codex-oauth',
          status: 'failed',
          failure_reason: 'runner startup failed',
          session_transport: 'moonmind_pty_ws',
        }),
      } as Response)
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          session_id: 'oas_settings_retry',
          runtime_id: 'codex_cli',
          profile_id: 'codex-oauth',
          status: 'pending',
          session_transport: 'moonmind_pty_ws',
        }),
      } as Response);
    vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([codexOauthProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth'));

    expect(await screen.findByText('OAuth: Failed')).toBeTruthy();
    fireEvent.click(profileAction('Retry', 'codex-oauth'));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/oauth-sessions/oas_settings_failed/reconnect',
        expect.objectContaining({ method: 'POST' }),
      );
    });
  });

  it('keeps applying OAuth status polls when one session poll is refused', async () => {
    vi.useFakeTimers();
    const session = (profileId: string, status: string) => ({
      session_id: `oas_${profileId}`,
      runtime_id: 'codex_cli',
      profile_id: profileId,
      status,
      session_transport: 'moonmind_pty_ws',
    });
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === '/api/v1/oauth-sessions' && init?.method === 'POST') {
        const { profile_id: profileId } = JSON.parse(String(init.body)) as { profile_id: string };
        return { ok: true, json: async () => session(profileId, 'awaiting_user') } as Response;
      }
      if (url === '/api/v1/oauth-sessions/oas_codex-oauth-a') {
        return jsonErrorResponse(404, { detail: 'OAuth session not found.' });
      }
      if (url === '/api/v1/oauth-sessions/oas_codex-oauth-b') {
        return { ok: true, json: async () => session('codex-oauth-b', 'failed') } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.spyOn(window, 'open').mockReturnValue(null);
    renderProviderProfilesManager([
      { ...codexOauthProfile, profile_id: 'codex-oauth-a' },
      { ...codexOauthProfile, profile_id: 'codex-oauth-b' },
    ]);

    fireEvent.click(profileAction('OAuth', 'codex-oauth-a'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    fireEvent.click(profileAction('OAuth', 'codex-oauth-b'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getAllByText('OAuth: Awaiting User')).toHaveLength(2);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    // The refused poll leaves its own session as it was without discarding
    // the other session's answer from the same poll.
    expect(screen.getByText('OAuth: Failed')).toBeTruthy();
    expect(screen.getAllByText('OAuth: Awaiting User')).toHaveLength(1);
  });

  it('shows distinct Claude credential method actions for supported claude_anthropic rows', () => {
    renderProviderProfilesManager([claudeCredentialProfile]);

    expect(profileAction('OAuth', 'claude-anthropic')).toBeTruthy();
    expect(profileAction('Use Anthropic API key', 'claude-anthropic')).toBeTruthy();
    expect(within(openProfileActions('claude-anthropic')).getAllByRole('menuitem', { name: 'OAuth' })).toHaveLength(1);
    expect(screen.getByText('Setup required')).toBeTruthy();
    expect(screen.getByText(/Reason: Missing credentials/i)).toBeTruthy();
    expect(screen.getByText('Claude credentials not connected')).toBeTruthy();
  });

  it('shows setup-required OAuth action for Codex OAuth setup profiles', () => {
    renderProviderProfilesManager([
      {
        ...codexOauthProfile,
        profile_id: 'codex-openai-oauth',
        runtime_id: 'codex_cli',
        provider_id: 'openai',
        provider_label: 'OpenAI',
        volume_ref: 'codex_auth_volume',
        volume_mount_path: '/home/app/.codex',
        enabled: false,
        auth_state: 'not_configured',
        disabled_reason: 'missing_credentials',
      },
    ]);

    expect(screen.getByText('Setup required')).toBeTruthy();
    expect(profileAction('OAuth', 'codex-openai-oauth')).toBeTruthy();
    // Readiness keeps Enable listed but unavailable, with its reason.
    const enable = queryProfileAction('Enable', 'codex-openai-oauth')!;
    expect(enable.getAttribute('aria-disabled')).toBe('true');
    expect(enable.textContent).toContain('Complete credential setup before enabling this profile.');
    fireEvent.click(enable);
    expect(screen.getByRole('menu', { name: 'codex-openai-oauth actions' })).toBeTruthy();
  });

  it('enrolls a Codex OpenAI API key through the provider API-key endpoint', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        status: 'ready',
        status_label: 'OpenAI API key ready',
        readiness: {
          connected: true,
          backing_secret_exists: true,
          launch_ready: true,
        },
      }),
    } as Response);

    renderProviderProfilesManager([codexApiKeySetupProfile]);
    fireEvent.click(profileAction('Use OpenAI API key', 'codex-openai-api-key'));
    expect(
      screen.getByRole('dialog', {
        name: 'OpenAI API key enrollment for codex-openai-api-key',
      }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), {
      target: { value: 'sk-openai-provider-test' },
    });
    fireEvent.click(
      screen.getByRole('button', { name: 'Validate and save OpenAI API key' }),
    );

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/codex-openai-api-key/credentials/api-key',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({ api_key: 'sk-openai-provider-test' }),
        }),
      );
    });
    expect(
      fetchSpy.mock.calls.some(([input]) => String(input).includes('/oauth-sessions')),
    ).toBe(false);
  });

  it('shows supported Claude OAuth lifecycle actions for connected claude_anthropic rows', () => {
    renderProviderProfilesManager([connectedClaudeCredentialProfile]);

    expect(
      profileAction('OAuth', 'claude-anthropic-connected'),
    ).toBeTruthy();
    expect(
      profileAction('Use Anthropic API key', 'claude-anthropic-connected'),
    ).toBeTruthy();
    expect(profileAction('Validate OAuth', 'claude-anthropic-connected')).toBeTruthy();
    expect(profileAction('Disconnect OAuth', 'claude-anthropic-connected')).toBeTruthy();
    expect(within(openProfileActions('claude-anthropic-connected')).getAllByRole('menuitem', { name: 'OAuth' })).toHaveLength(1);
    expect(screen.getByText('Claude OAuth ready')).toBeTruthy();
  });

  it('shows default API-key enrollment for Claude profiles without action metadata', () => {
    renderProviderProfilesManager([
      {
        ...claudeCredentialProfile,
        profile_id: 'claude-without-metadata',
        credential_source: 'secret_ref',
        runtime_materialization_mode: 'api_key_env',
        volume_ref: null,
        volume_mount_path: null,
        command_behavior: {},
      },
    ]);

    expect(queryProfileAction(/^OAuth$/, 'claude-without-metadata')).toBeNull();
    expect(
      profileAction('Use Anthropic API key', 'claude-without-metadata'),
    ).toBeTruthy();
    expect(queryProfileAction(/Validate OAuth/, 'claude-without-metadata')).toBeNull();
    expect(queryProfileAction(/Disconnect OAuth/, 'claude-without-metadata')).toBeNull();
  });

  it('shows Claude status without lifecycle actions when metadata has no actions', () => {
    renderProviderProfilesManager([
      {
        ...claudeCredentialProfile,
        profile_id: 'claude-status-only',
        command_behavior: {
          auth_strategy: 'claude_credential_methods',
          auth_state: 'enrollment_pending',
          auth_actions: [],
          auth_status_label: 'Claude enrollment pending',
        },
      },
    ]);

    expect(screen.getByText('Claude enrollment pending')).toBeTruthy();
    expect(queryProfileAction(/^OAuth$/, 'claude-status-only')).toBeNull();
    expect(queryProfileAction(/Use Anthropic API key/, 'claude-status-only')).toBeNull();
    expect(queryProfileAction(/Validate OAuth/, 'claude-status-only')).toBeNull();
    expect(queryProfileAction(/Disconnect OAuth/, 'claude-status-only')).toBeNull();
  });

  it('runs Claude OAuth lifecycle actions through API endpoints', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'ready' }),
    } as Response);
    const { onNotice } = renderProviderProfilesManager([connectedClaudeCredentialProfile]);

    fireEvent.click(profileAction('Validate OAuth', 'claude-anthropic-connected'));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/claude-anthropic-connected/oauth/validate',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    expect(onNotice).toHaveBeenCalledWith({
      level: 'ok',
      text: 'Claude OAuth validated for "claude-anthropic-connected".',
    });

    fireEvent.click(profileAction('Disconnect OAuth', 'claude-anthropic-connected'));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/claude-anthropic-connected/oauth/disconnect',
        expect.objectContaining({ method: 'POST' }),
      );
    });
  });

  it('starts a Claude OAuth session from the OAuth credential method action', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        session_id: 'oas_claude_settings_auth',
        runtime_id: 'claude_code',
        profile_id: 'claude-anthropic',
        status: 'pending',
        session_transport: 'moonmind_pty_ws',
      }),
    } as Response);
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('OAuth', 'claude-anthropic'));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/oauth-sessions',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    const [, requestInit] = fetchSpy.mock.calls[0] ?? [];
    const payload = JSON.parse(String((requestInit as RequestInit).body));
    expect(payload).toMatchObject({
      runtime_id: 'claude_code',
      profile_id: 'claude-anthropic',
      volume_ref: 'claude_auth_volume',
      volume_mount_path: '/home/app/.claude',
      account_label: 'Claude Anthropic OAuth',
    });
    expect(openSpy).toHaveBeenCalledWith(
      '/oauth-terminal?session_id=oas_claude_settings_auth',
      '_blank',
      'noopener,noreferrer',
    );
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('opens an Anthropic API-key enrollment drawer without terminal OAuth wording', () => {
    renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));

    const dialog = screen.getByRole('dialog', {
      name: 'Anthropic API key enrollment for claude-anthropic',
    });
    expect(dialog).toBeTruthy();
    expect(screen.getByText('not connected')).toBeTruthy();
    expect(screen.getByText('awaiting external step')).toBeTruthy();
    expect(screen.getByText(/Use an Anthropic API key for Claude Code launches/i)).toBeTruthy();
    expect(dialog.textContent).not.toMatch(/terminal OAuth/i);
  });

  it('advances to secure token paste and blocks empty submission', async () => {
    const { onNotice } = renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));

    expect(screen.getByText('awaiting token paste')).toBeTruthy();
    expect((screen.getByLabelText('Anthropic API key') as HTMLInputElement).type).toBe('password');

    fireEvent.click(screen.getByRole('button', { name: 'Validate and save Anthropic API key' }));

    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: 'Anthropic API key is required.',
      });
    });
  });

  it('submits the Anthropic API key through lifecycle states and never calls OAuth sessions', async () => {
    const submittedToken = 'sk-ant-test-token';
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        status: 'ready',
        status_label: 'Anthropic API key ready',
        readiness: {
          connected: true,
          last_validated_at: '2026-04-22T08:30:00Z',
          backing_secret_exists: true,
          launch_ready: true,
        },
      }),
    } as Response);

    renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('Anthropic API key'), {
      target: { value: submittedToken },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save Anthropic API key' }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/claude-anthropic/manual-auth/commit',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    const requestedUrls = fetchSpy.mock.calls.map(([url]) => String(url));
    expect(requestedUrls.some((url) => url.includes('/api/v1/oauth-sessions'))).toBe(false);
    const [, requestInit] = fetchSpy.mock.calls[0] ?? [];
    const payload = JSON.parse(String((requestInit as RequestInit).body));
    expect(payload).toEqual({ token: submittedToken });

    // MoonLadderStudios/MoonMind#4002: bounded pending is shown only while the
    // real request is outstanding, then the returned outcome — timed client
    // animations after the commit are not presented as backend phases.
    expect(await screen.findByText('validating token')).toBeTruthy();
    expect(await screen.findByText('ready')).toBeTruthy();
    expect(screen.queryByText('saving secret')).toBeNull();
    expect(screen.queryByText('updating profile')).toBeNull();
    expect(screen.queryByDisplayValue(submittedToken)).toBeNull();
    expect(await screen.findByText('Anthropic API key ready')).toBeTruthy();
  });

  it('ignores stale Claude enrollment responses after another profile is opened', async () => {
    const submittedToken = 'sk-ant-stale-token';
    let resolveCommit: (response: Response) => void = (_response: Response) => {
      throw new Error('Claude commit resolver was not initialized.');
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolveCommit = resolve;
        }),
    );
    const secondClaudeProfile: ProviderProfile = {
      ...claudeCredentialProfile,
      profile_id: 'claude-anthropic-secondary',
    };
    const { onNotice } = renderProviderProfilesManager([
      claudeCredentialProfile,
      secondClaudeProfile,
    ]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('Anthropic API key'), {
      target: { value: submittedToken },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save Anthropic API key' }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/claude-anthropic/manual-auth/commit',
        expect.objectContaining({ method: 'POST' }),
      );
    });

    fireEvent.click(
      profileAction('Use Anthropic API key', 'claude-anthropic-secondary'),
    );

    resolveCommit({
      ok: true,
      json: async () => ({
        status: 'ready',
        status_label: 'Stale Anthropic API key ready',
        readiness: { connected: true },
      }),
    } as Response);

    await new Promise((resolve) => window.setTimeout(resolve, 800));

    expect(
      screen.getByRole('dialog', {
        name: 'Anthropic API key enrollment for claude-anthropic-secondary',
      }),
    ).toBeTruthy();
    expect(screen.queryByText('Stale Anthropic API key ready')).toBeNull();
    expect(onNotice).not.toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining('claude-anthropic"') }),
    );
  });

  it('clears pasted token state after cancellation', () => {
    renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('Anthropic API key'), {
      target: { value: 'sk-ant-cancelled-token' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Cancel API key enrollment' }));

    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));

    expect((screen.getByLabelText('Anthropic API key') as HTMLInputElement).value).toBe('');
  });

  it('redacts validation failure text before rendering it', async () => {
    const submittedToken = 'sk-ant-submitted-secret';
    vi.spyOn(window, 'fetch').mockImplementation(async () =>
      jsonErrorResponse(422, {
        detail: {
          message: `Validation failed for ${submittedToken} and sk-ant-provider-secret`,
        },
      }),
    );

    renderProviderProfilesManager([claudeCredentialProfile]);

    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('Anthropic API key'), {
      target: { value: submittedToken },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save Anthropic API key' }));

    expect(await screen.findByText(/Validation failed for/)).toBeTruthy();
    expect(screen.getByText(/REDACTED/)).toBeTruthy();
    expect(screen.queryByText(submittedToken)).toBeNull();
    expect(screen.queryByText(/sk-ant-provider-secret/)).toBeNull();
    expect(screen.getByText('failed')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Return to API key paste' }));

    expect((screen.getByLabelText('Anthropic API key') as HTMLInputElement).value).toBe('');
  });

  it('renders structured Claude readiness metadata in the status column', () => {
    renderProviderProfilesManager([readyClaudeCredentialProfile]);

    expect(screen.getByText('Claude OAuth ready')).toBeTruthy();
    expect(screen.getByText('Claude connection: Connected')).toBeTruthy();
    expect(screen.getByText('Last validated: 2026-04-22T08:30:00Z')).toBeTruthy();
    expect(screen.getByText('Backing secret: Present')).toBeTruthy();
    expect(screen.getByText('Launch readiness: Ready')).toBeTruthy();
    expect(screen.getByText(/Previous token/)).toBeTruthy();
    expect(screen.queryByText(/sk-ant-secret/)).toBeNull();
  });

  it('renders provider profile readiness and launch metadata', () => {
    renderProviderProfilesManager([profileWithReadiness]);

    expect(screen.getByText('Readiness: Blocked')).toBeTruthy();
    expect(screen.getByText('Provider profile has launch blockers.')).toBeTruthy();
    expect(screen.getByText('Concurrency: 3')).toBeTruthy();
    expect(screen.getByText('Cooldown: 120s')).toBeTruthy();
    expect(screen.getByText('Priority: 250')).toBeTruthy();
    expect(screen.getByText('Tags: team, fast')).toBeTruthy();
    expect(screen.getByText('provider_api_key')).toBeTruthy();
    expect(screen.getByText('db://openai-team-key')).toBeTruthy();
    expect(screen.getByText(/Validation failed/)).toBeTruthy();
    expect(screen.queryByText(/sk-ant/)).toBeNull();
  });

  it.each([
    ['observation_unavailable', 'Provider check unavailable'],
    ['auth_expired', 'Credentials expired'],
    ['auth_revoked', 'Credentials revoked'],
    ['auth_invalid', 'Credentials rejected'],
    ['quota_wait', 'Waiting for provider quota'],
    ['capacity_wait', 'Waiting for provider capacity'],
    ['unsupported_selection', 'Unsupported selection'],
    ['ready', 'Ready'],
  ])('renders the structured readiness reason %s', (reason, label) => {
    renderProviderProfilesManager([{
      ...profileWithReadiness,
      readiness: { status: 'blocked', launch_ready: false, reason_code: reason, summary: 'Display text may vary', checks: [] },
    }]);
    expect(screen.getByText(`Provider status: ${label}`)).toBeTruthy();
  });

  it('refreshes observation, rejection, wait, and recovery reasons without changing launch authority', async () => {
    const { queryClient } = renderProviderProfilesManagerWithQuery([profileWithReadiness]);
    for (const [reason, label, ready] of [
      ['observation_unavailable', 'Provider check unavailable', true],
      ['auth_expired', 'Credentials expired', false],
      ['auth_revoked', 'Credentials revoked', false],
      ['quota_wait', 'Waiting for provider quota', true],
      ['capacity_wait', 'Waiting for provider capacity', true],
      ['ready', 'Ready', true],
    ] as const) {
      await act(async () => {
        queryClient.setQueryData(PROVIDER_PROFILE_QUERY_KEY, [{
          ...profileWithReadiness,
          enabled: ready,
          launch_ready: ready,
          auth_state: ready ? 'connected' : 'validation_failed',
          readiness: {
            status: ready ? 'ready' : 'blocked', launch_ready: ready,
            reason_code: reason, summary: 'A display message that does not control readiness', checks: [],
          },
        }]);
      });
      expect(await screen.findByText(`Provider status: ${label}`)).toBeTruthy();
      expect(screen.getByText(`Readiness: ${ready ? 'Ready' : 'Blocked'}`)).toBeTruthy();
    }
    expect(screen.queryByText('Provider status: Credentials expired')).toBeNull();
    expect(screen.queryByText('Provider status: Waiting for provider capacity')).toBeNull();
  });

  it('keeps the launch answer in the row while configuration sits one toggle away', () => {
    renderProviderProfilesManager([profileWithReadiness]);

    const row = screen.getByText('codex-diagnostic').closest('tr')!;
    const details = document.getElementById('provider-profile-details-codex-diagnostic')!;
    const toggle = within(row).getByRole('button', { name: 'Show details for codex-diagnostic' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.getAttribute('aria-controls')).toBe(details.id);
    expect(details.hidden).toBe(true);

    // Whether the profile can launch stays in the default row view.
    expect(within(row).getByText('Blocked')).toBeTruthy();
    // Capacity and credential internals are one disclosure away.
    for (const internal of ['Concurrency: 3', 'provider_api_key', 'Cooldown: 120s', 'db://openai-team-key']) {
      expect(details.contains(screen.getByText(internal))).toBe(true);
    }

    fireEvent.click(toggle);
    expect(details.hidden).toBe(false);
    expect(
      within(row).getByRole('button', { name: 'Hide details for codex-diagnostic' }).getAttribute('aria-expanded'),
    ).toBe('true');
  });

  it('opens the create form from an Add profile action instead of always showing it', () => {
    renderProviderProfilesManager([profile]);

    expect(screen.queryByRole('heading', { name: 'Create Profile' })).toBeNull();
    expect(screen.queryByText(/scroll down to create/i)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Add profile' }));

    expect(screen.getByRole('heading', { name: 'Create Profile' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add profile' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('heading', { name: 'Create Profile' })).toBeNull();
  });

  it('shows the create form directly when no profiles exist yet', () => {
    renderProviderProfilesManager([]);

    expect(screen.getByRole('heading', { name: 'Create Profile' })).toBeTruthy();
  });

  it('summarizes status as one pill and keeps the full diagnostics in the row details', () => {
    renderProviderProfilesManager([profileWithReadiness]);

    const statusCell = document.querySelector<HTMLElement>('td[data-label="Status"]')!;
    // One pill answers whether the profile can launch.
    expect(within(statusCell).getByText('Blocked')).toBeTruthy();
    expect(statusCell.querySelector('details')).toBeNull();

    // No information is lost: the dense diagnostics live in the collapsed details.
    const diagnostics = document.querySelector<HTMLElement>(
      '#provider-profile-details-codex-diagnostic .provider-profile-diagnostics',
    )!;
    expect(diagnostics.closest('tr')!.hidden).toBe(true);
    expect(diagnostics.textContent).toContain('Readiness: Blocked');
    expect(diagnostics.textContent).toContain('Provider profile has launch blockers.');
    expect(diagnostics.textContent).toContain('Validation failed');
  });

  it('shows a healthy profile as a single status pill with nothing else in the cell', () => {
    renderProviderProfilesManager([profile]);

    const statusCell = document.querySelector<HTMLElement>('td[data-label="Status"]')!;
    expect(statusCell.querySelector('.provider-profile-status')!.children).toHaveLength(1);
    expect(statusCell.textContent).toBe('Enabled');
  });

  it('describes SecretRef role bindings without plaintext values', () => {
    const rawSecret = 'sk-test-plaintext-never-render';
    renderProviderProfilesManager([
      {
        ...profileWithReadiness,
        secret_refs: {
          anthropic_api_key: 'db://claude-team-key',
        },
        readiness: {
          status: 'ready',
          launch_ready: true,
          summary: 'Provider profile is ready for launch.',
          checks: [],
        },
      },
    ]);

    expect(screen.getByText('anthropic_api_key')).toBeTruthy();
    expect(screen.getByText('db://claude-team-key')).toBeTruthy();
    expect(screen.getByText(/Role-aware SecretRefs/)).toBeTruthy();
    expect(screen.queryByText(rawSecret)).toBeNull();
  });

  it('shows read-only profile details without write controls', () => {
    renderReadOnlyProviderProfilesManager([profileWithReadiness]);

    expect(screen.getByText('codex-diagnostic')).toBeTruthy();
    expect(screen.getByText('Readiness: Blocked')).toBeTruthy();
    expect(screen.getByText('Provider profile has launch blockers.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Actions for / })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Create profile' })).toBeNull();
    expect(screen.queryByText('Create Provider Profile')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Add profile' })).toBeNull();
  });
});

describe('MoonLadderStudios/MoonMind#3820 guided provider-profile creation', () => {
  const openAiCapabilities = {
    version: 'provider-profile-creation-v1',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    supported: true,
    authentication_methods: [
      {
        id: 'oauth',
        label: 'OAuth',
        setup_action: 'oauth',
        launch_ready_after_setup: true,
        fields: {
          credential_source: {
            value: 'oauth_volume',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'OAuth enrollment owns the credential source.',
          },
          runtime_materialization_mode: {
            value: 'oauth_home',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'OAuth enrollment owns runtime materialization.',
          },
        },
        secret_roles: [],
        imported_volume: {
          supported: true,
          mount_path: '/home/app/.codex',
          source: 'runtime_provider_strategy',
          lock_reason: 'The runtime strategy owns the credential mount path.',
        },
      },
      {
        id: 'api_key',
        label: 'API key',
        setup_action: 'api_key',
        launch_ready_after_setup: true,
        fields: {
          credential_source: {
            value: 'secret_ref',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'Guided API-key setup owns the credential source.',
          },
          runtime_materialization_mode: {
            value: 'api_key_env',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'Guided API-key setup owns runtime materialization.',
          },
        },
        secret_roles: [
          {
            role: 'openai_api_key',
            label: 'OpenAI API key',
            required: true,
            compatible_schemes: ['db', 'env'],
          },
        ],
        imported_volume: {
          supported: false,
          mount_path: null,
          source: 'runtime_provider_strategy',
          lock_reason: 'API-key setup does not use a credential volume.',
        },
      },
    ],
    diagnostics: [],
  };

  function tierCapabilitiesResponse(url: string): Response | null {
    if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
      return {
        ok: true,
        json: async () => ({
          version: 'tier-cap-v1-test',
          profile_id: null,
          runtime_id: 'codex_cli',
          provider_id: 'openai',
          evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: false },
          tier_constraints: { min_count: 1, max_count: null },
          model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: 'General coding model', status: 'available', recommended: true }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', recommended: false }] },
          effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] },
          diagnostics: [],
        }),
      } as Response;
    }
    if (/\/api\/v1\/provider-profiles\/[^/]+\/capabilities/.test(url)) {
      return {
        ok: true,
        json: async () => ({
          version: 'tier-cap-v1-test-profile',
          profile_id: 'test-profile',
          runtime_id: 'codex_cli',
          provider_id: 'openai',
          evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false },
          tier_constraints: { min_count: 1, max_count: null },
          model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: 'General coding model', status: 'available', recommended: true }, { value: 'gpt-4o', label: 'GPT-4o', description: null, status: 'available', recommended: false }] },
          effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'low', label: 'Low', description: null, status: 'available', compatible_models: null }, { value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }, { value: 'high', label: 'High', description: null, status: 'available', compatible_models: null }, { value: 'xhigh', label: 'Extra high', description: null, status: 'available', compatible_models: null }] },
          diagnostics: [],
        }),
      } as Response;
    }
    return null;
  }

  function openAiCreationResponse(url: string): Response | null {
    const tier = tierCapabilitiesResponse(url);
    if (tier) return tier;
    if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
      return { ok: true, json: async () => openAiCapabilities } as Response;
    }
    if (!url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
      return null;
    }
    const authenticationMethod = new URL(url, 'https://moonmind.test').searchParams.get(
      'authentication_method',
    ) as 'oauth' | 'api_key';
    const capability = openAiCapabilities.authentication_methods.find(
      (method) => method.id === authenticationMethod,
    );
    const field = (value: unknown, editable = true, source = 'test_policy') => ({
      value,
      source,
      editable,
      required: false,
      lock_reason: editable ? null : 'Backend controlled.',
    });
    return {
      ok: true,
      json: async () => ({
        version: openAiCapabilities.version,
        supported: Boolean(capability),
        runtime_id: 'codex_cli',
        provider_id: 'openai',
        authentication_method: authenticationMethod,
        fields: capability
          ? {
              credential_source: field('none', false),
              runtime_materialization_mode: field(
                capability.fields.runtime_materialization_mode.value,
                false,
              ),
              secret_refs: field({}),
              volume_ref: field(null, false),
              volume_mount_path: field(null, false),
              max_parallel_runs: field(1, authenticationMethod !== 'oauth'),
              cooldown_after_429_seconds: field(300),
              rate_limit_policy: field('backoff'),
              enabled: field(false, false),
              is_default: field(false),
              command_behavior: field({}, false),
              user_tags: field([]),
              priority: field(100),
              clear_env_keys: field([], false),
            }
          : {},
        diagnostics: [],
        manual_creation_allowed: false,
        required_manual_fields: [],
      }),
    } as Response;
  }

  function mockCreationCapabilities() {
    return vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
  }

  async function selectOpenAiApiKeyCreation() {
    await chooseHarnessAndProvider('codex_cli', 'openai');
    const apiKey = await screen.findByLabelText('API key');
    fireEvent.click(apiKey);
  }

  it('shows capability-derived authentication while low-level plumbing stays collapsed', async () => {
    mockCreationCapabilities();
    renderProviderProfilesManager();

    await selectOpenAiApiKeyCreation();

    expect(screen.getByLabelText('OAuth')).toBeTruthy();
    expect(screen.getByLabelText('API key')).toBeTruthy();
    expect(screen.getByText('Connection: Setup required')).toBeTruthy();
    expect(
      screen.getByText('Launch readiness: Blocked until API-key setup succeeds.'),
    ).toBeTruthy();
    expect(screen.queryByLabelText('Credential source')).toBeNull();
    expect(screen.queryByLabelText('Materialization mode')).toBeNull();
    expect(screen.queryByLabelText(/Secret refs \(JSON/)).toBeNull();
    expect(screen.queryByLabelText('Volume ref')).toBeNull();

    const advanced = screen.getByLabelText('Show advanced options') as HTMLInputElement;
    expect(advanced.checked).toBe(false);
    fireEvent.click(advanced);

    expect(screen.getByText('Credential source: secret_ref')).toBeTruthy();
    expect(screen.getByText('Source: runtime_provider_strategy')).toBeTruthy();
    expect(
      screen.getByText('Locked: Guided API-key setup owns the credential source.'),
    ).toBeTruthy();
    expect(screen.getByLabelText('OpenAI API key (required)')).toBeTruthy();
    expect(screen.getByText('Compatible references: db://, env://')).toBeTruthy();
    expect(screen.queryByText('Owned by enrollment')).toBeNull();
    expect(screen.getAllByText('Not used')).toHaveLength(2);
  });

  it.each([
    'in order',
    'late OAuth preset',
    'late OAuth error',
  ])('creates a backend-preset profile and opens the one-way OpenAI API-key drawer (%s)', async (responseOrder) => {
    let finishOAuthPreset!: () => void;
    const oauthPresetPending = new Promise<void>((resolve) => {
      finishOAuthPreset = resolve;
    });
    let oauthPresetSignal: AbortSignal | null | undefined;
    const savedProfile = {
      profile_id: 'codex-guided-key',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: false,
      auth_state: 'api_key_pending',
      disabled_reason: 'missing_credentials',
      creation_capabilities: openAiCapabilities,
    } as ProviderProfile;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (
        responseOrder !== 'in order' &&
        url.includes('/creation-preset?') &&
        url.includes('authentication_method=oauth')
      ) {
        oauthPresetSignal = init?.signal;
        const decode = async () => {
          await oauthPresetPending;
          return responseOrder === 'late OAuth error'
            ? { detail: 'Superseded OAuth preset failed.' }
            : creationResponse!.json();
        };
        // Error bodies are read as text, so the failure also arrives late.
        return {
          ok: responseOrder !== 'late OAuth error',
          json: decode,
          text: async () => JSON.stringify(await decode()),
        } as Response;
      }
      if (creationResponse) return creationResponse;
      if (url === '/api/v1/provider-profiles') {
        const payload = JSON.parse(String(init?.body));
        expect(payload).toEqual(
          expect.objectContaining({
            profile_id: 'codex-guided-key',
            authentication_method: 'api_key',
            preset_version: 'provider-profile-creation-v1',
          }),
        );
        expect(payload).not.toHaveProperty('credential_source');
        expect(payload).not.toHaveProperty('runtime_materialization_mode');
        expect(payload).not.toHaveProperty('priority');
        return { ok: true, json: async () => savedProfile } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'codex-guided-key' },
    });
    await selectOpenAiApiKeyCreation();
    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    if (responseOrder !== 'in order') {
      // Decode the superseded request after the selected API-key preset loads.
      expect(oauthPresetSignal?.aborted).toBe(true);
      await act(async () => finishOAuthPreset());
      expect(screen.queryByText('Superseded OAuth preset failed.')).toBeNull();
    }
    // MoonLadderStudios/MoonMind#4002: action agrees with the guided continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    expect(
      await screen.findByRole('dialog', { name: 'OpenAI API key enrollment for codex-guided-key' }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    const keyInput = screen.getByLabelText('OpenAI API key') as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: 'one-way-test-key' } });
    expect(keyInput.value).toBe('one-way-test-key');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel API key enrollment' }));

    expect(screen.queryByDisplayValue('one-way-test-key')).toBeNull();
    expect(fetchSpy).toHaveBeenCalledTimes(5);
  });

  it('keeps a selected existing SecretRef and skips plaintext enrollment', async () => {
    const savedProfile = {
      profile_id: 'codex-guided-existing-key',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: { openai_api_key: 'db://OPENAI_API_KEY' },
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: true,
      auth_state: 'connected',
      creation_capabilities: openAiCapabilities,
    } as ProviderProfile;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      if (url === '/api/v1/provider-profiles') {
        expect(JSON.parse(String(init?.body))).toEqual(
          expect.objectContaining({
            secret_refs: { openai_api_key: 'db://OPENAI_API_KEY' },
          }),
        );
        return { ok: true, json: async () => savedProfile } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'codex-guided-existing-key' },
    });
    await selectOpenAiApiKeyCreation();
    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    fireEvent.change(screen.getByLabelText('OpenAI API key (required)'), {
      target: { value: 'db://OPENAI_API_KEY' },
    });
    // MoonLadderStudios/MoonMind#4002: guided continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
    expect(
      screen.queryByRole('dialog', {
        name: 'OpenAI API key enrollment for codex-guided-existing-key',
      }),
    ).toBeNull();
  });

  it('creates OAuth setup without typed volume metadata and starts enrollment', async () => {
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    const savedProfile = {
      profile_id: 'codex-guided-oauth',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'oauth',
      credential_source: 'none',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: false,
      auth_state: 'oauth_pending',
      disabled_reason: 'missing_credentials',
      volume_ref: 'moonmind_oauth_guided',
      volume_mount_path: '/home/app/.codex',
      creation_capabilities: openAiCapabilities,
    } as ProviderProfile;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      if (url === '/api/v1/provider-profiles') {
        const payload = JSON.parse(String(init?.body));
        expect(payload.authentication_method).toBe('oauth');
        expect(payload).not.toHaveProperty('volume_ref');
        expect(payload).not.toHaveProperty('volume_mount_path');
        return { ok: true, json: async () => savedProfile } as Response;
      }
      if (url === '/api/v1/oauth-sessions') {
        expect(JSON.parse(String(init?.body))).toEqual(
          expect.objectContaining({
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            profile_id: 'codex-guided-oauth',
            volume_ref: 'moonmind_oauth_guided',
            volume_mount_path: '/home/app/.codex',
          }),
        );
        return {
          ok: true,
          json: async () => ({
            session_id: 'oas_guided',
            runtime_id: 'codex_cli',
            profile_id: 'codex-guided-oauth',
            status: 'pending',
            session_transport: 'moonmind_pty_ws',
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    fireEvent.change(screen.getByLabelText(/Profile ID/), {
      target: { value: 'codex-guided-oauth' },
    });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('OAuth'));
    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    // MoonLadderStudios/MoonMind#4002: guided OAuth continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await waitFor(() => expect(openSpy).toHaveBeenCalledTimes(1));
    expect(fetchSpy).toHaveBeenCalledTimes(5);
  });

  it('preserves an unknown existing SecretRef role for inspection', () => {
    const profileWithUnknownRole = {
      profile_id: 'codex-unknown-role',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {
        openai_api_key: 'db://OPENAI_API_KEY',
        future_provider_role: 'env://FUTURE_PROVIDER_TOKEN',
      },
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: true,
      auth_state: 'connected',
      creation_capabilities: openAiCapabilities,
    } as ProviderProfile;

    renderProviderProfilesManager([profileWithUnknownRole]);
    fireEvent.click(profileAction('Edit'));

    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(true);

    expect(screen.getByText(/Unknown existing method: secret_ref → api_key_env/)).toBeTruthy();
    expect(screen.getByText('Unknown existing role: future_provider_role')).toBeTruthy();
    expect(screen.getByDisplayValue('env://FUTURE_PROVIDER_TOKEN')).toBeTruthy();
  });

  it('uses a production-shaped null method to preserve stale stored contract values', async () => {
    const staleProfile = {
      profile_id: 'codex-stale-contract',
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: null,
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'config_bundle',
      secret_refs: { openai_api_key: 'db://OPENAI_API_KEY' },
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: false,
      auth_state: 'disconnected',
      disabled_reason: 'disconnected',
      creation_capabilities: openAiCapabilities,
    } as ProviderProfile;
    let updatePayload: Record<string, unknown> | null = null;
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === '/api/v1/provider-profiles/codex-stale-contract') {
        updatePayload = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return { ok: true, json: async () => staleProfile } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([staleProfile]);

    fireEvent.click(profileAction('Edit'));

    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(true);
    expect(screen.getByText('Unknown existing method: secret_ref → config_bundle. The stored contract remains inspectable and is not replaced by a supported method automatically.')).toBeTruthy();
    expect(screen.getByText('Credential source: secret_ref')).toBeTruthy();
    expect(screen.getByText('Materialization mode: config_bundle')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(updatePayload).not.toBeNull());
    expect(updatePayload).not.toHaveProperty('authentication_method');
    expect(updatePayload).not.toHaveProperty('credential_source');
    expect(updatePayload).not.toHaveProperty('runtime_materialization_mode');
    expect(updatePayload).not.toHaveProperty('provider_id');
    expect(updatePayload).not.toHaveProperty('secret_refs');
    expect(updatePayload).not.toHaveProperty('volume_ref');
    expect(updatePayload).not.toHaveProperty('volume_mount_path');
    expect(updatePayload).not.toHaveProperty('command_behavior');
  });

  it('validates imported OAuth volumes through the distinct expert flow', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      if (url === '/api/v1/provider-profiles/credential-volume/validate') {
        expect(JSON.parse(String(init?.body))).toEqual({
          runtime_id: 'codex_cli',
          provider_id: 'openai',
          volume_ref: 'existing-codex-home',
        });
        return {
          ok: true,
          json: async () => ({
            status: 'validated',
            volume_ref: 'existing-codex-home',
            volume_mount_path: '/home/app/.codex',
            source: 'validated_import',
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('OAuth'));
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    fireEvent.click(screen.getByRole('button', { name: 'Use an existing credential volume' }));
    fireEvent.change(screen.getByLabelText('Existing credential volume'), {
      target: { value: 'existing-codex-home' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Validate imported volume' }));

    expect(await screen.findByText('Validated imported volume')).toBeTruthy();
    expect(screen.getByText('Derived mount path: /home/app/.codex')).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/v1/provider-profiles/credential-volume/validate',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  // ── MoonLadderStudios/MoonMind#4001: request/draft ownership ──
  const minimaxCapabilities = {
    version: 'provider-profile-creation-v1',
    runtime_id: 'codex_cli',
    provider_id: 'minimax',
    supported: true,
    authentication_methods: [
      {
        ...openAiCapabilities.authentication_methods[1],
        label: 'MiniMax API key (expert)',
        secret_roles: [],
      },
    ],
    diagnostics: [],
  };
  const LOADING_MODEL_CHOICES = 'Loading model choices from backend capabilities…';

  function staleTierCapabilities(message: string) {
    return {
      version: 'tier-cap-v1-stale',
      profile_id: null,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      evidence: { source: 'runtime_draft', credential_generation: null, image_ref: null, observed_at: null, stale: true },
      tier_constraints: { min_count: 1, max_count: null },
      model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [] },
      effort: { supported: false, runtime_default: null, allow_custom: false, application: 'native', options: [] },
      diagnostics: [{ code: 'stale_test', severity: 'warning', message }],
    };
  }

  it('ignores superseded creation-capability responses after A-to-B-to-A identity changes', async () => {
    const pendingCapabilities: Array<() => void> = [];
    let capabilityRequests = 0;
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        capabilityRequests += 1;
        const providerId = new URL(url, 'https://moonmind.test').searchParams.get('provider_id');
        const payload = providerId === 'minimax' ? minimaxCapabilities : openAiCapabilities;
        if (capabilityRequests === 3) {
          return { ok: true, json: async () => payload } as Response;
        }
        const pending = deferredResponse();
        pendingCapabilities.push(() => pending.release(payload));
        return pending.response;
      }
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    await chooseProvider('minimax');
    await chooseProvider('openai');
    fireEvent.click(await screen.findByLabelText('OAuth'));
    expect(capabilityRequests).toBe(3);

    // The superseded B and A requests finish decoding after A owns the draft.
    await act(async () => pendingCapabilities[1]!());
    await act(async () => pendingCapabilities[0]!());

    expect(screen.queryByLabelText('MiniMax API key (expert)')).toBeNull();
    expect((screen.getByLabelText('OAuth') as HTMLInputElement).checked).toBe(true);
  });

  it('keeps draft tier loading and choices owned by the newest runtime/provider request', async () => {
    const pendingTiers = new Map<string, (payload: unknown) => void>();
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        const providerId = new URL(url, 'https://moonmind.test').searchParams.get('provider_id')!;
        const pending = deferredResponse();
        pendingTiers.set(providerId, pending.release);
        return pending.response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        const providerId = new URL(url, 'https://moonmind.test').searchParams.get('provider_id');
        const payload = providerId === 'minimax' ? minimaxCapabilities : openAiCapabilities;
        return { ok: true, json: async () => payload } as Response;
      }
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    await chooseProvider('minimax');
    await waitFor(() => expect(pendingTiers.has('minimax')).toBe(true));
    expect(screen.getByText(LOADING_MODEL_CHOICES)).toBeTruthy();

    await act(async () => pendingTiers.get('openai')!(staleTierCapabilities('Stale OpenAI tier choices')));

    expect(screen.getByText(LOADING_MODEL_CHOICES)).toBeTruthy();
    expect(screen.queryByText('Stale OpenAI tier choices')).toBeNull();
    expect(screen.queryByText(/Model choices could not be refreshed/)).toBeNull();

    await act(async () => pendingTiers.get('minimax')!(staleTierCapabilities('Current MiniMax tier choices')));
    expect(screen.queryByText(LOADING_MODEL_CHOICES)).toBeNull();
    expect(screen.getByText('Current MiniMax tier choices')).toBeTruthy();
  });

  const editableOpenAiProfile = (profileId: string): ProviderProfile =>
    ({
      profile_id: profileId,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'api_key_env',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: true,
      auth_state: 'connected',
      model_tiers: [{ label: 'Default', model: 'gpt-5.5', effort: 'medium', parameters: {}, annotations: {} }],
      default_model_tier: 1,
      creation_capabilities: openAiCapabilities,
    }) as ProviderProfile;

  it('starts a first-party draft from the backend template without overwriting edits', async () => {
    const template = {
      model_tiers: [
        { label: 'Astra', family: 'astra', model_mode: 'automatic', model: null, effort: 'medium', parameters: {}, annotations: {} },
        { label: 'Sol', family: 'sol', model_mode: 'automatic', model: null, effort: 'medium', parameters: {}, annotations: {} },
        { label: 'Terra', family: 'terra', model_mode: 'automatic', model: null, effort: 'medium', parameters: {}, annotations: {} },
        { label: 'Luna', family: 'luna', model_mode: 'automatic', model: null, effort: 'medium', parameters: {}, annotations: {} },
      ],
      default_model_tier: 2,
    };
    const late = deferredResponse();
    let draftRequests = 0;
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        draftRequests += 1;
        if (draftRequests > 1) return late.response;
        const base = await tierCapabilitiesResponse(url)!.json();
        const families = [
          { value: 'astra', label: 'Astra', resolved_model: 'gpt-6-astra', status: 'unverified', source: 'cold_start_placeholder', reason: null },
          { value: 'sol', label: 'Sol', resolved_model: 'gpt-6.1-sol', status: 'unverified', source: 'cold_start_placeholder', reason: null },
        ];
        return { ok: true, json: async () => ({ ...base, families, recommended_policy: template }) } as Response;
      }
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('OAuth'));
    expect((await screen.findByLabelText('Tier 4 model mode')).textContent).toContain('Luna — Latest automatically');
    for (const [index, family] of ['Astra', 'Sol'].entries()) {
      const tier = `Tier ${index + 1}`;
      const model = screen.getByLabelText(`${tier} model`) as HTMLSelectElement;
      expect(model.selectedOptions[0]?.textContent).toBe('Latest automatically');
      expect(screen.getByLabelText(`${tier} model mode`).textContent).toBe(`${family} — Latest automatically · medium`);
    }
    expect((screen.getByRole('radio', { name: 'Default tier' }) as HTMLInputElement).value).toBe(
      screen.getByLabelText('Tier 2 model mode').closest('li')?.getAttribute('data-tier-client-id'),
    );

    fireEvent.change(screen.getByLabelText('Tier 1 effort'), { target: { value: 'high' } });
    await chooseProvider('minimax');
    await act(async () => late.release({ ...(await tierCapabilitiesResponse('/api/v1/provider-profiles/capabilities?x')!.json()), recommended_policy: null }));

    // The edited draft survives a later capability response.
    expect(screen.getByLabelText('Tier 4 model mode').textContent).toContain('Luna — Latest automatically');
    expect((screen.getByLabelText('Tier 1 effort') as HTMLSelectElement).value).toBe('high');
  });

  it('keeps a same-identity profile tier refresh from clearing the newer request state', async () => {
    const pendingProfileTiers: Array<{ release: (payload: unknown) => void; ok: boolean }> = [];
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/api/v1/provider-profiles/codex-edit/capabilities') {
        const ok = pendingProfileTiers.length > 0;
        const pending = deferredResponse(ok);
        pendingProfileTiers.push({ release: pending.release, ok });
        return pending.response;
      }
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([editableOpenAiProfile('codex-edit')]);

    fireEvent.click(profileAction('Edit'));
    await chooseProvider('minimax');
    await waitFor(() => expect(pendingProfileTiers).toHaveLength(2));

    // The superseded request for the same profile fails after the refresh starts.
    await act(async () => pendingProfileTiers[0]!.release({ detail: 'Superseded tier refresh failed.' }));

    expect(screen.getByText(LOADING_MODEL_CHOICES)).toBeTruthy();
    expect(screen.queryByText('Superseded tier refresh failed.')).toBeNull();

    await act(async () => pendingProfileTiers[1]!.release(staleTierCapabilities('Refreshed profile tier choices')));
    expect(screen.queryByText(LOADING_MODEL_CHOICES)).toBeNull();
    expect(screen.getByText('Refreshed profile tier choices')).toBeTruthy();
  });

  it('ignores the previous edit target tier response after switching profiles', async () => {
    const pendingByProfile = new Map<string, (payload: unknown) => void>();
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      const match = url.match(/^\/api\/v1\/provider-profiles\/([^/]+)\/capabilities$/);
      if (match) {
        const pending = deferredResponse();
        pendingByProfile.set(match[1]!, pending.release);
        return pending.response;
      }
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([
      editableOpenAiProfile('codex-first'),
      editableOpenAiProfile('codex-second'),
    ]);

    fireEvent.click(profileAction('Edit', 'codex-first'));
    fireEvent.click(profileAction('Edit', 'codex-second'));
    await waitFor(() => expect(pendingByProfile.has('codex-second')).toBe(true));

    await act(async () => pendingByProfile.get('codex-first')!(staleTierCapabilities('First profile tier choices')));

    expect(screen.getByText(LOADING_MODEL_CHOICES)).toBeTruthy();
    expect(screen.queryByText('First profile tier choices')).toBeNull();
  });

  it.each([
    ['the volume changes', 'volume'],
    ['the authentication method changes and returns', 'authentication'],
  ])('does not authorize a late imported-volume validation after %s', async (_label, change) => {
    const validation = deferredResponse();
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      const creationResponse = openAiCreationResponse(url);
      if (creationResponse) return creationResponse;
      if (url === '/api/v1/provider-profiles/credential-volume/validate') {
        return validation.response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('OAuth'));
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    fireEvent.click(screen.getByRole('button', { name: 'Use an existing credential volume' }));
    fireEvent.change(screen.getByLabelText('Existing credential volume'), {
      target: { value: 'existing-codex-home' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Validate imported volume' }));

    if (change === 'volume') {
      fireEvent.change(screen.getByLabelText('Existing credential volume'), {
        target: { value: 'other-codex-home' },
      });
    } else {
      fireEvent.click(screen.getByLabelText('API key'));
      fireEvent.click(screen.getByLabelText('OAuth'));
      fireEvent.click(screen.getByRole('button', { name: 'Use an existing credential volume' }));
    }

    await act(async () =>
      validation.release({
        status: 'validated',
        volume_ref: 'existing-codex-home',
        volume_mount_path: '/home/app/.codex',
        source: 'validated_import',
      }),
    );

    expect(screen.queryByText('Validated imported volume')).toBeNull();
    expect(screen.queryByText('existing-codex-home')).toBeNull();
  });
});

describe('MoonLadderStudios/MoonMind#3348 tier editor', () => {
  const tierProfile: ProviderProfile = {
    profile_id: 'tier-profile',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'secret_ref',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
    model_tiers: [
      { label: 'Plan', model: 'gpt-5.5', effort: 'medium', parameters: {}, annotations: {} },
      { label: 'Impl', model: 'gpt-5.5', effort: 'xhigh', parameters: {}, annotations: {} },
      { label: 'Docs', model: 'gpt-5.3', effort: 'xhigh', parameters: {}, annotations: {} },
    ],
    default_model_tier: 2,
  };

  it('shows tier count and default tier in collection and +N more when needed', () => {
    renderProviderProfilesManager([tierProfile]);
    expect(screen.getByText('3 tiers · Default: Tier 2')).toBeTruthy();
    expect(screen.getByText('+1 more')).toBeTruthy();
    expect(screen.getByLabelText('tier-profile model tier mapping')).toBeTruthy();
  });

  it('displays Runtime default for null model/effort and repair when empty', () => {
    const emptyProfile: ProviderProfile = { ...tierProfile, profile_id: 'empty-profile', model_tiers: [], default_model_tier: 1 };
    renderProviderProfilesManager([emptyProfile]);
    expect(screen.getByText('Tier policy unavailable · needs repair')).toBeTruthy();
  });

  it('renders tier editor section with ordered cards and default state', () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    expect(screen.getByText('Model & effort tiers')).toBeTruthy();
    expect(screen.getAllByText(/Tier 1/)[0]).toBeTruthy();
    expect(screen.getByLabelText('Tier 2 label')).toBeTruthy();
    expect(screen.getByLabelText('Use Tier 1 as default')).toBeTruthy();
    expect(screen.getByLabelText('Default tier')).toBeTruthy();
  });

  it('offers one Add tier action after the ordered tier list', () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    const addButton = screen.getByRole('button', { name: 'Add tier' });
    const tierList = screen.getByRole('list', { name: 'Model and effort tiers' });
    expect(tierList.compareDocumentPosition(addButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getAllByText(/Future launches use the saved policy/)).toHaveLength(1);
  });

  it('offers a max effort above xhigh when capabilities are unavailable', () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    const effort = screen.getByLabelText('Tier 1 effort') as HTMLSelectElement;
    expect(Array.from(effort.options).map((o) => o.value)).toEqual(['__runtime_default__', 'low', 'medium', 'high', 'xhigh', 'max']);
    fireEvent.change(effort, { target: { value: 'max' } });
    expect(effort.value).toBe('max');
    expect(screen.getByText('Resolves to gpt-5.5 · max')).toBeTruthy();
  });

  it('offers backend-advertised Max above Extra high and saves it', async () => {
    const effortOptions = [
      { value: 'low', label: 'Low' },
      { value: 'medium', label: 'Medium' },
      { value: 'high', label: 'High' },
      { value: 'xhigh', label: 'Extra high' },
      { value: 'max', label: 'Max' },
    ].map((o) => ({ ...o, description: null, status: 'available', compatible_models: null }));
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/capabilities')) {
        return { ok: true, json: async () => ({ version: 'tier-cap-v1-max', profile_id: tierProfile.profile_id, runtime_id: tierProfile.runtime_id, provider_id: tierProfile.provider_id, evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false }, tier_constraints: { min_count: 1, max_count: null }, model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available' }, { value: 'gpt-5.3', label: 'GPT-5.3', description: null, status: 'available' }] }, effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: effortOptions }, diagnostics: [] }) } as Response;
      }
      return { ok: true, json: async () => tierProfile } as Response;
    });
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    const effort = screen.getByLabelText('Tier 3 effort') as HTMLSelectElement;
    await waitFor(() => expect(Array.from(effort.options).map((o) => o.textContent)).toEqual(['Runtime default — medium', 'Low', 'Medium', 'High', 'Extra high', 'Max']));
    fireEvent.change(effort, { target: { value: 'max' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => String((init as RequestInit | undefined)?.body ?? '').includes('model_tiers'))).toBe(true));
    const saveCall = fetchSpy.mock.calls.find(([, init]) => String((init as RequestInit | undefined)?.body ?? '').includes('model_tiers'));
    const payload = JSON.parse(String((saveCall?.[1] as RequestInit).body));
    expect(payload.model_tiers.map((tier: { effort: string | null }) => tier.effort)).toEqual(['medium', 'xhigh', 'max']);
  });

  it('honors model-specific effort compatibility and blocks a newly incompatible tier', async () => {
    const supportedModel = 'opencode-go/future-model';
    const seededModel = 'opencode-go/muse-spark-1.3-contributor';
    const profile: ProviderProfile = {
      ...tierProfile,
      runtime_id: 'opencode',
      provider_id: 'opencode-go',
      model_tiers: [
        { label: 'Seeded', model: seededModel, effort: 'xhigh', parameters: {}, annotations: {} },
        { label: 'Other', model: supportedModel, effort: 'xhigh', parameters: {}, annotations: {} },
      ],
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      if (String(input).includes('/capabilities')) {
        return { ok: true, json: async () => ({
          version: 'tier-cap-model-efforts', profile_id: profile.profile_id,
          runtime_id: profile.runtime_id, provider_id: profile.provider_id,
          evidence: { source: 'profile_catalog_evidence', stale: false },
          model: { runtime_default: seededModel, allow_custom: true, options: [seededModel, supportedModel].map((value) => ({ value, label: value, status: 'available' })) },
          effort: { runtime_default: 'medium', options: [
            { value: 'xhigh', label: 'Extra high', status: 'available', compatible_models: null },
            { value: 'max', label: 'Max', status: 'available', compatible_models: [supportedModel] },
          ] }, diagnostics: [],
        }) } as Response;
      }
      return { ok: true, json: async () => profile } as Response;
    });
    const { onNotice } = renderProviderProfilesManager([profile]);
    fireEvent.click(profileAction('Edit'));
    const seededEffort = screen.getByLabelText('Tier 1 effort') as HTMLSelectElement;
    const otherEffort = screen.getByLabelText('Tier 2 effort') as HTMLSelectElement;
    await waitFor(() => expect(within(seededEffort).getByRole('option', { name: 'Max' }).hasAttribute('disabled')).toBe(true));
    expect(within(otherEffort).getByRole('option', { name: 'Max' }).hasAttribute('disabled')).toBe(false);
    fireEvent.change(screen.getByLabelText('Tier 1 model'), { target: { value: '__runtime_default__' } });
    expect(within(seededEffort).getByRole('option', { name: 'Max' }).hasAttribute('disabled')).toBe(true);
    fireEvent.change(otherEffort, { target: { value: 'max' } });
    fireEvent.change(screen.getByLabelText('Tier 2 model'), { target: { value: seededModel } });
    expect(otherEffort.value).toBe('max');
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    expect(onNotice).toHaveBeenCalledWith(expect.objectContaining({ level: 'error', text: expect.stringContaining('unavailable for this model') }));
    expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(false);
    fireEvent.change(otherEffort, { target: { value: 'xhigh' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
  });

  it('preserves an unchanged saved unavailable effort during an unrelated edit', async () => {
    const profile = { ...tierProfile, model_tiers: [{ ...tierProfile.model_tiers![0], effort: 'max' }], default_model_tier: 1 };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      if (String(input).includes('/capabilities')) {
        return { ok: true, json: async () => ({
          version: 'tier-cap-unavailable', profile_id: profile.profile_id,
          model: { runtime_default: 'gpt-5.5', options: [] },
          effort: { options: [{ value: 'max', label: 'Max', status: 'unavailable', compatible_models: [] }] },
          diagnostics: [],
        }) } as Response;
      }
      return { ok: true, json: async () => profile } as Response;
    });
    renderProviderProfilesManager([profile]);
    fireEvent.click(profileAction('Edit'));
    const effort = screen.getByLabelText('Tier 1 effort') as HTMLSelectElement;
    await waitFor(() => expect(within(effort).getByRole('option', { name: 'Max (unavailable)' }).hasAttribute('disabled')).toBe(true));
    expect(effort.value).toBe('max');
    fireEvent.change(screen.getByLabelText('Tier 1 label'), { target: { value: 'Updated label' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
    const saveCall = fetchSpy.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH');
    const payload = JSON.parse(String((saveCall?.[1] as RequestInit).body));
    expect(payload.model_tiers[0]).toMatchObject({ label: 'Updated label', effort: 'max' });
  });

  it('can append and duplicate tiers without renumbering existing tiers', async () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.click(screen.getByRole('button', { name: 'Add tier' }));
    expect(screen.getByLabelText('Tier 4 label')).toBeTruthy();
    expect(screen.getByText('4 tiers · Default: Tier 2')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Duplicate Tier 1 as new last tier'));
    expect(screen.getByLabelText('Tier 5 label')).toBeTruthy();
    const tier5 = screen.getByLabelText('Tier 5 label') as HTMLInputElement;
    expect(tier5.value).toBe('Plan copy');
  });

  it('prevents removal of only remaining tier', () => {
    const singleTier: ProviderProfile = {
      ...tierProfile,
      model_tiers: [{ label: 'Only', model: null, effort: null, parameters: {}, annotations: {} }],
      default_model_tier: 1,
    };
    renderProviderProfilesManager([singleTier]);
    fireEvent.click(profileAction('Edit'));
    const removeBtn = screen.getByLabelText('Remove Tier 1') as HTMLButtonElement;
    expect(removeBtn.disabled).toBe(true);
  });

  it('middle-tier removal previews ordinal changes', async () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.click(screen.getByLabelText('Remove Tier 2'));
    expect(await screen.findByText('Remove Tier 2?')).toBeTruthy();
    expect(screen.getByText('Tier 3: Docs → becomes Tier 2')).toBeTruthy();
    expect(screen.getByText('Existing historical runs do not change.')).toBeTruthy();
  });

  it('removing default requires reviewed replacement default', async () => {
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.click(screen.getByLabelText('Remove Tier 2'));
    expect(await screen.findByText('Choose a replacement default tier:')).toBeTruthy();
    const replacement = screen.getAllByLabelText(/Tier \d/ as unknown as string);
    expect(replacement.length).toBeGreaterThan(0);
  });

  it('saves only canonical ordered tier policy not legacy fields (MoonLadderStudios/MoonMind#3348)', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/capabilities')) {
        return { ok: true, json: async () => ({ version: 'tier-cap-v1-test', profile_id: tierProfile.profile_id, runtime_id: tierProfile.runtime_id, provider_id: tierProfile.provider_id, evidence: { source: 'profile_catalog_evidence', credential_generation: 1, image_ref: null, observed_at: null, stale: false }, tier_constraints: { min_count: 1, max_count: null }, model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [{ value: 'gpt-5.5', label: 'GPT-5.5', description: null, status: 'available' }] }, effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [{ value: 'medium', label: 'Medium', description: null, status: 'available', compatible_models: null }] }, diagnostics: [] }) } as Response;
      }
      return { ok: true, json: async () => ({ ...tierProfile, model_tiers: tierProfile.model_tiers, default_model_tier: 2 }) } as Response;
    });
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText('Tier 1 label'), { target: { value: 'Plan updated' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    const saveCall2 = fetchSpy.mock.calls.find((call) => { const init = call[1] as RequestInit | undefined; return Boolean(init?.body && String(init.body).includes('model_tiers')); });
    const payload = JSON.parse(String((saveCall2?.[1] as RequestInit)?.body ?? '{}'));
    expect(payload.model_tiers[0].label).toBe('Plan updated');
    expect(payload.default_model_tier).toBe(2);
    expect(payload).not.toHaveProperty('default_model');
    expect(payload).not.toHaveProperty('default_effort');
  });

  function patchPayload(fetchSpy: { mock: { calls: unknown[][] } }) {
    const call = fetchSpy.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH');
    return JSON.parse(String((call?.[1] as RequestInit).body));
  }

  it('offers one Edit action that focuses the editor with saved settings and tiers', async () => {
    renderProviderProfilesManager([tierProfile]);
    const actions = within(openProfileActions('tier-profile')).getAllByRole('menuitem').map((item) => item.textContent);
    expect(actions.filter((label) => label?.includes('Edit'))).toEqual(['Edit']);
    fireEvent.click(profileAction('Edit'));
    const heading = screen.getByRole('heading', { name: 'Edit Profile: tier-profile' });
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect((screen.getByLabelText(/Max parallel runs/) as HTMLInputElement).value).toBe('1');
    expect(screen.getByRole('list', { name: 'Model and effort tiers' })).toBeTruthy();
    expect((screen.getByLabelText('Tier 3 label') as HTMLInputElement).value).toBe('Docs');
    expect((screen.getByLabelText('Tier 3 effort') as HTMLSelectElement).value).toBe('xhigh');
  });

  it('saves a tier change and an ordinary field change through one draft without rewriting untouched data', async () => {
    const profile: ProviderProfile = {
      ...tierProfile,
      secret_refs: { api_key: 'env://OPENAI_API_KEY' },
      model_tiers: [
        { label: 'Plan', model: 'gpt-5.5', effort: 'medium', parameters: { temperature: 0.2 }, annotations: { source: 'operator' } },
        { label: 'Impl', model: 'gpt-5.5', effort: 'xhigh', parameters: { vendor_flag: 'keep' }, annotations: { note: 'unknown-but-kept' } },
      ],
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => profile } as Response);
    renderProviderProfilesManager([profile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText('Tier 1 effort'), { target: { value: 'high' } });
    fireEvent.change(screen.getByLabelText(/Max parallel runs/), { target: { value: '3' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
    const payload = patchPayload(fetchSpy);
    expect(payload.max_parallel_runs).toBe(3);
    expect(payload.model_tiers).toEqual([
      { label: 'Plan', model: 'gpt-5.5', effort: 'high', parameters: { temperature: 0.2 }, annotations: { source: 'operator' } },
      { label: 'Impl', model: 'gpt-5.5', effort: 'xhigh', parameters: { vendor_flag: 'keep' }, annotations: { note: 'unknown-but-kept' } },
    ]);
    expect(payload.default_model_tier).toBe(2);
    for (const untouched of ['secret_refs', 'provider_id', 'cooldown_after_429_seconds', 'rate_limit_policy', 'enabled']) {
      expect(payload).not.toHaveProperty(untouched);
    }
  });

  it('leaves untouched tier policy out of an ordinary field update', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => tierProfile } as Response);
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText(/Max parallel runs/), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
    const payload = patchPayload(fetchSpy);
    expect(payload.max_parallel_runs).toBe(2);
    expect(payload).not.toHaveProperty('model_tiers');
    expect(payload).not.toHaveProperty('default_model_tier');
  });

  it('cancel discards tier and field edits without saving', () => {
    const fetchSpy = vi.spyOn(window, 'fetch');
    renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText('Tier 1 label'), { target: { value: 'Changed' } });
    fireEvent.change(screen.getByLabelText(/Max parallel runs/), { target: { value: '4' } });
    fireEvent.click(screen.getByRole('button', { name: 'Cancel edit' }));
    expect(fetchSpy.mock.calls.some(([, init]) => ['PATCH', 'PUT', 'POST'].includes(String((init as RequestInit | undefined)?.method)))).toBe(false);
    fireEvent.click(profileAction('Edit'));
    expect((screen.getByLabelText('Tier 1 label') as HTMLInputElement).value).toBe('Plan');
    expect((screen.getByLabelText(/Max parallel runs/) as HTMLInputElement).value).toBe('1');
  });

  it('blocks Save on invalid tier JSON and keeps the raw text in the draft', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => tierProfile } as Response);
    const { onNotice } = renderProviderProfilesManager([tierProfile]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText('Tier 1 label'), { target: { value: 'Plan updated' } });
    const parameters = screen.getByLabelText('Tier 1 parameters') as HTMLTextAreaElement;
    fireEvent.change(parameters, { target: { value: '{"temperature": ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));

    await waitFor(() => expect(onNotice).toHaveBeenCalledWith(expect.objectContaining({ level: 'error' })));
    expect(onNotice).not.toHaveBeenCalledWith(expect.objectContaining({ level: 'ok' }));
    expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(false);
    const invalid = screen.getByLabelText('Tier 1 parameters') as HTMLTextAreaElement;
    expect(invalid.value).toBe('{"temperature": ');
    expect(invalid.getAttribute('aria-invalid')).toBe('true');
    expect(document.activeElement).toBe(invalid);

    fireEvent.change(invalid, { target: { value: '{"temperature": 0.4}' } });
    expect(invalid.getAttribute('aria-invalid')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
    expect(patchPayload(fetchSpy).model_tiers[0]).toMatchObject({ label: 'Plan updated', parameters: { temperature: 0.4 } });
  });

  it('counts invalid tier JSON as an unsaved draft', () => {
    vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => tierProfile } as Response);
    const queryClient = choicesQueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <SettingsDraftGuardProvider>
            <ProviderProfilesManager
              profiles={[tierProfile]}
              secretSlugs={[]}
              onNotice={vi.fn()}
              queryClient={queryClient}
              defaultTaskModelByRuntime={{}}
            />
          </SettingsDraftGuardProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(profileAction('Edit'));
    fireEvent.change(screen.getByLabelText('Tier 2 annotations'), { target: { value: '{"note": "unfinished' } });
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
  });

  it('waits for a Harness before offering model choices', async () => {
    vi.spyOn(window, 'fetch').mockResolvedValue({ ok: false, status: 404, json: async () => ({}) } as Response);
    renderProviderProfilesManager([]);
    const model = screen.getByLabelText('Tier 1 model') as HTMLSelectElement;
    expect(Array.from(model.options).map((option) => option.value)).toEqual(['__runtime_default__']);
    expect(screen.getByText('Choose a Harness and Provider to see model choices.')).toBeTruthy();
  });

  it('offers no guessed models when profile capabilities fail to load', async () => {
    const claudeProfile: ProviderProfile = {
      ...tierProfile,
      runtime_id: 'claude_code',
      provider_id: 'anthropic',
      model_tiers: [{ label: 'Plan', model: 'claude-opus-5-5', effort: null, parameters: {}, annotations: {} }],
      default_model_tier: 1,
    };
    vi.spyOn(window, 'fetch').mockImplementation(async () =>
      jsonErrorResponse(503, { detail: 'Model discovery unavailable.' }),
    );
    renderProviderProfilesManager([claudeProfile]);
    fireEvent.click(profileAction('Edit'));
    await screen.findByText('Model discovery unavailable.');
    const model = screen.getByLabelText('Tier 1 model') as HTMLSelectElement;
    expect(model.value).toBe('claude-opus-5-5');
    expect(Array.from(model.options).map((option) => option.value)).toEqual(['__runtime_default__', 'claude-opus-5-5']);
  });

  it('repairs a profile with no saved tiers through Edit', async () => {
    const brokenProfile: ProviderProfile = { ...tierProfile, model_tiers: [], default_model_tier: 1 };
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => brokenProfile } as Response);
    renderProviderProfilesManager([brokenProfile]);
    expect(screen.getByText('Tier policy unavailable · needs repair')).toBeTruthy();
    fireEvent.click(profileAction('Edit'));
    expect(screen.getByText('Invalid saved default: Tier 1')).toBeTruthy();
    expect((screen.getByLabelText('Tier 1 effort') as HTMLSelectElement).value).toBe('__runtime_default__');
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH')).toBe(true));
    const payload = patchPayload(fetchSpy);
    expect(payload.model_tiers).toHaveLength(1);
    expect(payload.model_tiers[0]).toMatchObject({ model: null, effort: null });
    expect(payload.default_model_tier).toBe(1);
  });

  it('read-only users see complete ordered policy as values', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <ProviderProfilesManager profiles={[tierProfile]} secretSlugs={[]} onNotice={vi.fn()} queryClient={queryClient} canWriteProviderProfiles={false} />
      </QueryClientProvider>,
    );
    expect(screen.queryByRole('button', { name: /^Actions for / })).toBeNull();
    expect(screen.getByText('3 tiers · Default: Tier 2')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add tier' })).toBeNull();
    // the full mapping is reachable without edit mode
    expect(screen.getByRole('button', { name: 'Show details for tier-profile' })).toBeTruthy();
  });
});

describe('MoonLadderStudios/MoonMind#3815 cross-boundary verification (#3822 coverage)', () => {
  const baseProfile: ProviderProfile = {
    profile_id: 'cross-profile',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'secret_ref',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
  };

  it('standard creation form follows Identity -> Authentication -> Tiers -> Capacity -> default -> advanced order', () => {
    renderProviderProfilesManager();
    const form = document.querySelector('form');
    const html = form?.innerHTML ?? '';
    const identityIdx = html.indexOf('Identity');
    const authIdx = html.indexOf('Authentication and readiness');
    const tiersIdx = html.indexOf('Model &amp; effort tiers');
    const capacityIdx = html.indexOf('Capacity');
    const defaultIdx = html.indexOf('Preferred for');
    const advancedIdx = html.indexOf('Show advanced options');
    expect(identityIdx).toBeGreaterThan(-1);
    expect(authIdx).toBeGreaterThan(identityIdx);
    expect(tiersIdx).toBeGreaterThan(authIdx);
    expect(capacityIdx).toBeGreaterThan(tiersIdx);
    expect(defaultIdx).toBeGreaterThan(capacityIdx);
    expect(advancedIdx).toBeGreaterThan(defaultIdx);
  });

  it('Show advanced options is collapsed by default and connected via aria-controls', () => {
    renderProviderProfilesManager();
    const checkbox = screen.getByLabelText('Show advanced options') as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    expect(checkbox.getAttribute('aria-controls')).toBe('provider-profile-advanced-region');
    expect(document.getElementById('provider-profile-advanced-region')).toBeNull();
    // progressive disclosure: hidden validation error auto-expands is covered by save error handling
  });

  it('launch-safety metadata is read-only for guided preset and editable with warning for manual', async () => {
    // Guided preset: clear_env_keys read-only
    const field = (value: unknown, editable = true, source = 'runtime_provider_isolation_policy') => ({
      value, source, editable, required: false, lock_reason: editable ? null : 'Environment clearing is backend-owned launch security policy.',
    });
    const preset = {
      version: 'provider-profile-create-v1-test',
      supported: true,
      runtime_id: 'codex_cli', provider_id: 'openai', authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false), runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}), volume_ref: field(null, false), volume_mount_path: field(null, false),
        max_parallel_runs: field(1), cooldown_after_429_seconds: field(300), rate_limit_policy: field('backoff'),
        enabled: field(false, false), is_default: field(false), command_behavior: field({}, false),
        user_tags: field([]), priority: field(100), clear_env_keys: field(['MINIMAX_API_KEY'], false),
      }, diagnostics: [], manual_creation_allowed: false, required_manual_fields: [],
    };
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => ({
          version: preset.version, runtime_id: 'codex_cli', provider_id: 'openai', supported: true,
          authentication_methods: [{ id: 'api_key', label: 'API key', setup_action: 'api_key', launch_ready_after_setup: true, fields: preset.fields, secret_roles: [], imported_volume: { supported: false, mount_path: null, source: 'test', lock_reason: 'no' } }], diagnostics: [],
        })} as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => preset } as Response;
      }
      throw new Error(`Unexpected ${url}`);
    });
    renderProviderProfilesManager();
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    expect(screen.getByText(/Launch environment isolation — clear environment keys/)).toBeTruthy();
    expect(screen.getByText(/Value: MINIMAX_API_KEY/)).toBeTruthy();
    expect(screen.getAllByText(/Source: runtime_provider_isolation_policy/).length).toBeGreaterThan(0);
    expect(screen.queryByLabelText('Clear env keys')).toBeNull();
    expect(screen.queryByText(/manual expert path/)).toBeNull();
  });

  it('readiness gates is_default checkbox when blocked', () => {
    const blockedProfile: ProviderProfile = {
      ...baseProfile, profile_id: 'blocked-default', is_default: false,
      readiness: { status: 'blocked', launch_ready: false, summary: 'blocked', checks: [{ id: 'secret_refs', label: 'SecretRef', status: 'error', message: 'missing' }] },
    };
    renderProviderProfilesManager([blockedProfile]);
    fireEvent.click(profileAction('Edit'));
    const checkbox = screen.getByLabelText('Preferred profile') as HTMLInputElement;
    expect(checkbox.disabled).toBe(true);
    expect(screen.getByText(/Preferred profile assignment is disabled until launch readiness succeeds/)).toBeTruthy();
  });

  it('allows demoting an unready default profile while blocking assignment', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ ...baseProfile, profile_id: 'blocked-current-default', is_default: false }),
    } as Response);
    const currentDefault: ProviderProfile = {
      ...baseProfile, profile_id: 'blocked-current-default', is_default: true,
      readiness: { status: 'blocked', launch_ready: false, summary: 'blocked', checks: [{ id: 'secret_refs', label: 'SecretRef', status: 'error', message: 'missing' }] },
    };
    renderProviderProfilesManager([currentDefault]);
    fireEvent.click(profileAction('Edit'));
    const checkbox = screen.getByLabelText('Preferred profile') as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
    expect(checkbox.disabled).toBe(false);
    expect(screen.getByText(/may clear this checkbox to demote it/)).toBeTruthy();

    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole('button', { name: 'Update provider profile' }));

    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/blocked-current-default',
        expect.objectContaining({ method: 'PATCH' }),
      );
    });
    const patchCall = fetchSpy.mock.calls.find(
      ([url, init]) =>
        url === '/api/v1/provider-profiles/blocked-current-default' &&
        (init as RequestInit | undefined)?.method === 'PATCH',
    );
    expect(patchCall).toBeTruthy();
    const [, requestInit] = patchCall ?? [];
    expect(JSON.parse(String((requestInit as RequestInit).body)).is_default).toBe(false);
  });

  it('applies the create-time default intent after API-key enrollment succeeds', async () => {
    const field = (value: unknown, editable = true) => ({ value, source: 'test', editable, required: false, lock_reason: null });
    const preset = {
      version: 'provider-profile-create-v1-test', supported: true, runtime_id: 'codex_cli', provider_id: 'openai', authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false), runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}), volume_ref: field(null, false), volume_mount_path: field(null, false),
        max_parallel_runs: field(1), cooldown_after_429_seconds: field(300), rate_limit_policy: field('backoff'),
        enabled: field(false, false), is_default: field(false), command_behavior: field({ auth_strategy: 'api_key_env' }, false),
        user_tags: field([]), priority: field(100), clear_env_keys: field(['OPENAI_API_KEY'], false),
      }, diagnostics: [], manual_creation_allowed: false, required_manual_fields: [],
    };
    const savedProfile: ProviderProfile = {
      profile_id: 'intent-profile', runtime_id: 'codex_cli', provider_id: 'openai',
      credential_source: 'none', runtime_materialization_mode: 'api_key_env', secret_refs: {},
      max_parallel_runs: 1, cooldown_after_429_seconds: 300, rate_limit_policy: 'backoff',
      enabled: false, is_default: false, auth_state: 'not_configured', disabled_reason: 'missing_credentials',
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => ({
          version: preset.version, runtime_id: 'codex_cli', provider_id: 'openai', supported: true,
          authentication_methods: [{ id: 'api_key', label: 'API key', setup_action: 'api_key', launch_ready_after_setup: true, fields: preset.fields, secret_roles: [], imported_volume: { supported: false, mount_path: null, source: 'test', lock_reason: 'no' } }], diagnostics: [],
        })} as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => preset } as Response;
      }
      if (url === '/api/v1/provider-profiles' && init?.method === 'POST') {
        return { ok: true, json: async () => savedProfile } as Response;
      }
      if (url === '/api/v1/provider-profiles/intent-profile/credentials/api-key' && init?.method === 'POST') {
        return { ok: true, json: async () => ({
          status: 'ready', status_label: 'OpenAI API key ready',
          readiness: { connected: true, backing_secret_exists: true, launch_ready: true },
        })} as Response;
      }
      if (url === '/api/v1/provider-profiles/intent-profile' && init?.method === 'PATCH') {
        return { ok: true, json: async () => ({ ...savedProfile, is_default: true })} as Response;
      }
      throw new Error(`Unexpected fetch: ${url} ${String(init?.method)}`);
    });

    renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'intent-profile' } });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByLabelText('Preferred profile'));
    // MoonLadderStudios/MoonMind#4002: guided continuation.
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    // Guided API-key setup opens automatically; the checked default intent
    // must survive creation (which stores is_default=false) and apply after
    // enrollment succeeds.
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-openai-intent-test' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));

    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([input, init]) =>
        input === '/api/v1/provider-profiles/intent-profile' && (init as RequestInit)?.method === 'PATCH',
      )).toBe(true);
    });
    const patchCall = fetchSpy.mock.calls.find(([input, init]) =>
      input === '/api/v1/provider-profiles/intent-profile' && (init as RequestInit)?.method === 'PATCH',
    );
    expect(JSON.parse(String((patchCall?.[1] as RequestInit).body))).toEqual({ is_default: true });
  });

  it('does not copy another profile’s OAuth label into an unrelated draft', async () => {
    const profileA: ProviderProfile = {
      ...baseProfile, profile_id: 'profile-a', account_label: 'Account A',
      credential_source: 'oauth_volume', runtime_materialization_mode: 'oauth_home',
      secret_refs: {}, volume_ref: 'codex_auth_volume', volume_mount_path: '/home/app/.codex',
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === '/api/v1/oauth-sessions' && init?.method === 'POST') {
        return { ok: true, json: async () => ({
          session_id: 'oas_label_scope', runtime_id: 'codex_cli', profile_id: 'profile-a',
          status: 'awaiting_user', session_transport: 'none',
        })} as Response;
      }
      if (url === '/api/v1/oauth-sessions/oas_label_scope/finalize' && init?.method === 'POST') {
        return { ok: true, json: async () => ({ status: 'succeeded' })} as Response;
      }
      if (url.startsWith('/api/v1/oauth-sessions/oas_label_scope') && (!init?.method || init.method === 'GET')) {
        return { ok: true, json: async () => ({
          session_id: 'oas_label_scope', runtime_id: 'codex_cli', profile_id: 'profile-a',
          status: 'succeeded', session_transport: 'none',
        })} as Response;
      }
      throw new Error(`Unexpected fetch: ${url} ${String(init?.method)}`);
    });
    vi.spyOn(window, 'open').mockReturnValue(null);

    renderProviderProfilesManager([profileA]);
    // Draft a new, unrelated profile while A's OAuth session is in flight.
    fireEvent.click(screen.getByRole('button', { name: 'Add profile' }));
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'profile-b' } });
    fireEvent.click(profileAction('OAuth', 'profile-a'));
    fireEvent.click(await findProfileAction('Finalize', 'profile-a'));
    await screen.findByText('OAuth: Succeeded');

    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/v1/oauth-sessions/oas_label_scope/finalize',
      expect.objectContaining({ method: 'POST' }),
    );
    expect((screen.getByLabelText(/Account label/) as HTMLInputElement).value).toBe('');
  });

  it('resets edit-mode advanced options to the backend preset without flipping default', async () => {
    const field = (value: unknown, editable = true) => ({ value, source: 'test', editable, required: false, lock_reason: null });
    const preset = {
      version: 'provider-profile-create-v1-test', supported: true, runtime_id: 'codex_cli', provider_id: 'openai', authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false), runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}), volume_ref: field(null, false), volume_mount_path: field(null, false),
        max_parallel_runs: field(1), cooldown_after_429_seconds: field(300), rate_limit_policy: field('backoff'),
        enabled: field(false, false), is_default: field(false), command_behavior: field({}, false),
        user_tags: field([]), priority: field(100), clear_env_keys: field(['OPENAI_API_KEY'], false),
      }, diagnostics: [], manual_creation_allowed: false, required_manual_fields: [],
    };
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => preset } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const editable = {
      ...baseProfile, profile_id: 'edit-preset', authentication_method: 'api_key',
      is_default: true, cooldown_after_429_seconds: 120,
      creation_capabilities: {
        version: 'v1', runtime_id: 'codex_cli', provider_id: 'openai', supported: true,
        authentication_methods: [{ id: 'api_key', label: 'API key', setup_action: 'api_key', launch_ready_after_setup: true, fields: {}, secret_roles: [], imported_volume: { supported: false, mount_path: null, source: 'test', lock_reason: 'no' } }], diagnostics: [],
      },
    } as ProviderProfile;
    renderProviderProfilesManager([editable]);
    fireEvent.click(profileAction('Edit'));
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    await screen.findByText('Reset advanced options to recommended');
    fireEvent.click(screen.getByText('Reset advanced options to recommended'));
    fireEvent.click(screen.getByRole('button', { name: 'Apply reset' }));

    expect((screen.getByLabelText(/Cooldown after 429/) as HTMLInputElement).value).toBe('300');
    expect((screen.getByLabelText('Preferred profile') as HTMLInputElement).checked).toBe(true);
  });

  it('Reset advanced options to recommended shows preview distinguishing concrete vs omit vs recalculated', async () => {
    const field = (value: unknown, editable = true) => ({ value, source: 'test', editable, required: false, lock_reason: null });
    const preset = {
      version: 'provider-profile-create-v1-test', supported: true, runtime_id: 'codex_cli', provider_id: 'openai', authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false), runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}), volume_ref: field(null, false), volume_mount_path: field(null, false),
        max_parallel_runs: field(1), cooldown_after_429_seconds: field(300), rate_limit_policy: field('backoff'),
        enabled: field(false, false), is_default: field(false), command_behavior: field({}, false),
        user_tags: field([]), priority: field(100), clear_env_keys: field(['OPENAI_API_KEY'], false),
      }, diagnostics: [], manual_creation_allowed: false, required_manual_fields: [],
    };
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => ({
          version: preset.version, runtime_id: 'codex_cli', provider_id: 'openai', supported: true,
          authentication_methods: [{ id: 'api_key', label: 'API key', setup_action: 'api_key', launch_ready_after_setup: true, fields: preset.fields, secret_roles: [], imported_volume: { supported: false, mount_path: null, source: 'test', lock_reason: 'no' } }], diagnostics: [],
        })} as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) return { ok: true, json: async () => preset } as Response;
      throw new Error(`Unexpected ${url}`);
    });
    renderProviderProfilesManager();
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    expect(screen.getByText('Reset advanced options to recommended')).toBeTruthy();
    fireEvent.click(screen.getByText('Reset advanced options to recommended'));
    expect(screen.getByText(/Preview — recommended values will replace draft overrides/)).toBeTruthy();
    expect(screen.getByText(/cooldown_after_429_seconds: 300 \(concrete recommended\)/)).toBeTruthy();
    expect(screen.getByText(/clear_env_keys: OPENAI_API_KEY — recalculated security fields/)).toBeTruthy();
    expect(screen.getByText(/omitted to inherit backend-derived values/)).toBeTruthy();
  });

  it('existing custom advanced values remain discoverable and round-trippable during edit', () => {
    const customProfile = {
      ...baseProfile, profile_id: 'custom-advanced', provider_label: 'Custom', secret_refs: { unknown_role: 'db://custom-secret' },
      creation_capabilities: {
        version: 'v1', runtime_id: 'codex_cli', provider_id: 'openai', supported: true,
        authentication_methods: [{ id: 'api_key', label: 'API key', setup_action: 'api_key', launch_ready_after_setup: true, fields: {}, secret_roles: [], imported_volume: { supported: false, mount_path: null, source: 'test', lock_reason: 'no' } }], diagnostics: [],
      },
    } as ProviderProfile;
    renderProviderProfilesManager([customProfile]);
    fireEvent.click(profileAction('Edit'));
    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(true);
    expect(screen.getByDisplayValue('db://custom-secret')).toBeTruthy();
  });
});

describe('MoonLadderStudios/MoonMind#4002 truthful creation actions', () => {
  it('resolves the full action matrix from one snapshot', () => {
    const base = {
      isEditing: false,
      isPending: false,
      authenticationMethod: 'api_key' as const,
      presetLoading: false,
      presetSupported: true as boolean | null,
      presetError: null,
      presetDiagnostic: null,
      manualCreationAllowed: false,
      setupContinuationAvailable: true,
      canWrite: true,
    };
    expect(resolveCreationAction(base)).toEqual({
      label: 'Create and connect',
      disabled: false,
      reason: null,
    });
    expect(
      resolveCreationAction({ ...base, setupContinuationAvailable: false }).label,
    ).toBe('Create profile');
    expect(
      resolveCreationAction({ ...base, manualCreationAllowed: true }),
    ).toEqual({ label: 'Save disabled profile', disabled: false, reason: null });
    expect(resolveCreationAction({ ...base, isEditing: true })).toEqual({
      label: 'Update provider profile',
      disabled: false,
      reason: null,
    });
    expect(resolveCreationAction({ ...base, isPending: true })).toEqual({
      label: 'Saving…',
      disabled: true,
      reason: null,
    });
    const noMethod = resolveCreationAction({ ...base, authenticationMethod: '' });
    expect(noMethod.disabled).toBe(true);
    expect(noMethod.reason).toContain('authentication method');
    const waiting = resolveCreationAction({ ...base, presetSupported: null });
    expect(waiting.disabled).toBe(true);
    expect(waiting.reason).toContain('Waiting for the backend creation preset');
    const loading = resolveCreationAction({ ...base, presetLoading: true, presetSupported: null });
    expect(loading.disabled).toBe(true);
    // A completed preset failure surfaces its error instead of the waiting state.
    const failed = resolveCreationAction({
      ...base,
      presetSupported: null,
      presetError: 'Failed to load the Provider Profile creation preset.',
    });
    expect(failed.disabled).toBe(true);
    expect(failed.reason).toBe('Failed to load the Provider Profile creation preset.');
    const unsupported = resolveCreationAction({
      ...base,
      presetSupported: false,
      presetDiagnostic: 'Use the authorized manual profile path.',
    });
    expect(unsupported.disabled).toBe(true);
    expect(unsupported.reason).toBe('Use the authorized manual profile path.');
    const unsupportedWithoutDiagnostic = resolveCreationAction({
      ...base,
      presetSupported: false,
      presetDiagnostic: null,
    });
    expect(unsupportedWithoutDiagnostic.reason).toBe(
      'This Harness, provider, and authentication combination is unsupported.',
    );
    const noWrite = resolveCreationAction({ ...base, canWrite: false });
    expect(noWrite.disabled).toBe(true);
    expect(noWrite.reason).toContain('permission');
  });

  it('derives setup continuation from the backend-declared method, not the method name alone', () => {
    expect(setupContinuationAvailableForCreate('oauth', 'oauth', true, false)).toBe(true);
    // A validated imported-volume setup is already complete: no continuation.
    expect(setupContinuationAvailableForCreate('oauth', 'oauth', true, true)).toBe(false);
    expect(setupContinuationAvailableForCreate('api_key', 'api_key', true, false)).toBe(true);
    // Declared method without a setup handler is not a continuation.
    expect(setupContinuationAvailableForCreate('api_key', 'none', false, false)).toBe(false);
    expect(setupContinuationAvailableForCreate('api_key', 'api_key', false, false)).toBe(false);
    expect(setupContinuationAvailableForCreate('none', 'none', false, false)).toBe(false);
    expect(setupContinuationAvailableForCreate('', 'oauth', true, false)).toBe(false);
  });
});

describe('MoonLadderStudios/MoonMind#4002 immutable submitted operation', () => {
  function submissionFor(formOverrides = {}) {
    const form = { ...defaultFormState('codex_cli'), profileId: 'op-a', ...formOverrides };
    const tier = runtimeDefaultTierDraft();
    return captureSubmittedProfileOperation({
      form,
      editingProfileId: null,
      tierDrafts: [tier],
      defaultTierClientId: tier.clientId,
      tierBaseline: [{ ...tier }],
      tierBaselineDefaultId: tier.clientId,
      formBaseline: defaultFormState('codex_cli'),
      presetVersion: 'v1',
      presetSupported: true,
      creationPresetSnapshot: null,
      manualCreation: false,
      setupAction: 'api_key',
      launchReadyAfterSetup: true,
      importedVolumeValidated: false,
      importedVolumeRef: '',
    });
  }

  it('captures the full operation and rejects mismatched response identities', () => {
    const submission = submissionFor();
    expect(submission.kind).toBe('create');
    expect(submission.profileId).toBe('op-a');
    expect(saveResponseIdentityMatches('op-a', submission)).toBe(true);
    expect(saveResponseIdentityMatches('op-other', submission)).toBe(false);
    expect(saveResponseIdentityMatches(undefined, submission)).toBe(false);
  });

  it('keeps ownership only while no other draft was opened or edited', () => {
    const submission = submissionFor();
    // Untouched draft: still owned.
    expect(
      submissionOwnsCurrentForm({ ...submission.formSnapshot }, null, submission),
    ).toBe(true);
    // Untouched draft with matching tier snapshots: still owned.
    expect(
      submissionOwnsCurrentForm(
        { ...submission.formSnapshot },
        null,
        submission,
        submission.tierDraftsSnapshot.map((tier) => ({ ...tier })),
        submission.defaultTierClientIdSnapshot,
      ),
    ).toBe(true);
    // Draft B edited while A was pending: A no longer owns the form.
    const editedB = { ...submission.formSnapshot, accountLabel: 'B edits' };
    expect(submissionOwnsCurrentForm(editedB, null, submission)).toBe(false);
    // Another profile opened for editing: ownership lost and kind differs.
    expect(submissionOwnsCurrentForm({ ...submission.formSnapshot }, 'op-b', submission)).toBe(
      false,
    );
  });

  it('loses ownership when tier drafts change after submit', () => {
    const submission = submissionFor();
    const retiered = submission.tierDraftsSnapshot.map((tier) => ({
      ...tier,
      model: 'other-model',
    }));
    expect(
      submissionOwnsCurrentForm(
        { ...submission.formSnapshot },
        null,
        submission,
        retiered,
        submission.defaultTierClientIdSnapshot,
      ),
    ).toBe(false);
    expect(
      submissionOwnsCurrentForm(
        { ...submission.formSnapshot },
        null,
        submission,
        submission.tierDraftsSnapshot,
        'another-default-tier',
      ),
    ).toBe(false);
  });

  it('classifies lost acknowledgments without swallowing server validation', () => {
    expect(isLostSaveAcknowledgment(new TypeError('Failed to fetch'))).toBe(true);
    expect(isLostSaveAcknowledgment(new Error('NetworkError when attempting to fetch resource.'))).toBe(
      true,
    );
    // A 2xx with an undecodable body may already have committed the profile.
    expect(
      isLostSaveAcknowledgment(
        new AmbiguousSaveAcknowledgmentError('Save confirmed but unreadable.'),
      ),
    ).toBe(true);
    expect(
      isLostSaveAcknowledgment(
        new ApiError(422, 'Unprocessable Entity', '', {
          message: 'Profile ID is required.',
          code: 'validation',
        }),
      ),
    ).toBe(false);
    expect(isLostSaveAcknowledgment(new Error('Choose a supported authentication method.'))).toBe(
      false,
    );
  });
});

describe('MoonLadderStudios/MoonMind#4002 collapsed advanced summary', () => {
  it('reports recommended, custom, attention, and unavailable states', () => {
    const ready = {
      presetState: 'ready' as const,
      presetErrorText: null,
      hasUnknownAuthenticationMethod: false,
      presetUnsupportedWithoutManual: false,
      unsupportedDetail: null,
      tierPolicyChanged: false,
      deviations: [] as string[],
    };
    expect(computeAdvancedPolicySummary(ready).tone).toBe('recommended');
    const custom = computeAdvancedPolicySummary({
      ...ready,
      tierPolicyChanged: false,
      deviations: ['rate limiting', 'routing tags'],
    });
    expect(custom.tone).toBe('custom');
    expect(custom.text).toBe('Custom advanced policy · 2 overrides: rate limiting, routing tags');
    expect(custom.overrideCount).toBe(2);
    const attention = computeAdvancedPolicySummary({
      ...ready,
      hasUnknownAuthenticationMethod: true,
    });
    expect(attention.tone).toBe('attention');
    expect(attention.text).toContain('Needs attention');
    expect(attention.text).toContain('unknown authentication method');
    // Attention takes precedence over reassurance even with deviations.
    const attentionWithDeviations = computeAdvancedPolicySummary({
      ...ready,
      hasUnknownAuthenticationMethod: true,
      deviations: ['priority'],
    });
    expect(attentionWithDeviations.tone).toBe('attention');
    const unavailable = computeAdvancedPolicySummary({ ...ready, presetState: 'missing' });
    expect(unavailable.tone).toBe('unavailable');
    expect(unavailable.text).toContain('unavailable');
  });

  it('compares typed values with key-order invariance and excludes generated metadata', () => {
    const baseline = defaultFormState('codex_cli');
    const pristine = { ...baseline };
    expect(collectAdvancedControlDeviations(pristine, baseline)).toEqual([]);
    // JSON key order is not a change.
    const reordered = {
      ...baseline,
      commandBehavior: '{"b":1,"a":2}',
    };
    const baselineOrdered = { ...baseline, commandBehavior: '{"a":2,"b":1}' };
    expect(collectAdvancedControlDeviations(reordered, baselineOrdered)).toEqual([]);
    // Generated OAuth/isolation metadata never counts as a user override.
    const generatedOnly = { ...baseline, clearEnvKeysText: 'OPENAI_API_KEY' };
    expect(collectAdvancedControlDeviations(generatedOnly, baseline)).toEqual([]);
    // Real authoring counts each top-level control once with allowlisted labels.
    const authored = {
      ...baseline,
      cooldownAfter429Seconds: '900',
      tagsText: 'team, preferred',
      volumeRef: '  ',
      priority: '5',
    };
    const deviations = collectAdvancedControlDeviations(authored, baseline);
    expect(deviations).toEqual(['rate limiting', 'routing tags', 'priority']);
    const summary = computeAdvancedPolicySummary({
      presetState: 'ready',
      presetErrorText: null,
      hasUnknownAuthenticationMethod: false,
      presetUnsupportedWithoutManual: false,
      unsupportedDetail: null,
      tierPolicyChanged: false,
      deviations,
    });
    expect(summary.text).not.toContain('db://');
    expect(summary.text).not.toContain('OPENAI_API_KEY');
  });

  it('keeps identity-only edits out of the advanced summary', () => {
    const baseline = defaultFormState('codex_cli');
    // Account label renders in the always-visible Identity fieldset.
    const identityOnly = { ...baseline, accountLabel: 'team account' };
    expect(collectAdvancedControlDeviations(identityOnly, baseline)).toEqual([]);
  });

  it('counts provider label and execution configuration as advanced overrides', () => {
    const baseline = defaultFormState('codex_cli');
    const labeled = { ...baseline, providerLabel: 'Preferred provider' };
    expect(collectAdvancedControlDeviations(labeled, baseline)).toEqual(['provider label']);
    const configured = {
      ...baseline,
      executionConfiguration: JSON.stringify({ profileId: 'p', version: 2, digest: 'd' }),
    };
    expect(collectAdvancedControlDeviations(configured, baseline)).toEqual([
      'execution configuration',
    ]);
  });

  it('reports manual creation state instead of recommended settings', () => {
    const recommended = 'Using recommended API key launch settings';
    expect(
      resolveAdvancedRecommendedText({
        manualCreationAllowed: true,
        isEditing: false,
        presetReady: true,
        recommendedLaunchSettingsText: recommended,
      }),
    ).toBe('Manual creation — profile will be saved disabled');
    expect(
      resolveAdvancedRecommendedText({
        manualCreationAllowed: false,
        isEditing: true,
        presetReady: false,
        recommendedLaunchSettingsText: recommended,
      }),
    ).toBe('Preserving the existing launch contract');
    expect(
      resolveAdvancedRecommendedText({
        manualCreationAllowed: false,
        isEditing: false,
        presetReady: true,
        recommendedLaunchSettingsText: recommended,
      }),
    ).toBe(recommended);
  });
});

describe('MoonLadderStudios/MoonMind#4002 deferred default intent storage', () => {
  function memoryStorage() {
    const store = new Map<string, string>();
    return {
      getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
      setItem: (key: string, value: string) => {
        store.set(key, value);
      },
      removeItem: (key: string) => {
        store.delete(key);
      },
    };
  }

  it('round-trips pending intents and tolerates corrupt or missing storage', () => {
    const storage = memoryStorage();
    expect(loadPersistedDefaultIntents(storage)).toEqual([]);
    persistDefaultIntents(
      [
        { profileId: 'profile-a', priorDefaultProfileId: 'profile-old' },
        { profileId: 'profile-b', priorDefaultProfileId: null },
        { profileId: 'profile-a', priorDefaultProfileId: 'profile-old' },
      ],
      storage,
    );
    expect(loadPersistedDefaultIntents(storage)).toEqual([
      { profileId: 'profile-a', priorDefaultProfileId: 'profile-old' },
      { profileId: 'profile-b', priorDefaultProfileId: null },
    ]);
    expect(storage.getItem(PENDING_DEFAULT_INTENT_STORAGE_KEY)).not.toContain('secret');
    storage.setItem(PENDING_DEFAULT_INTENT_STORAGE_KEY, 'not-json{{{');
    expect(loadPersistedDefaultIntents(storage)).toEqual([]);
    expect(loadPersistedDefaultIntents(null)).toEqual([]);
    persistDefaultIntents([{ profileId: 'x', priorDefaultProfileId: null }], null);
  });

  it('reads legacy string-only intents without a captured prior default', () => {
    const storage = memoryStorage();
    storage.setItem(
      PENDING_DEFAULT_INTENT_STORAGE_KEY,
      JSON.stringify(['legacy-a', '  ', 42, null]),
    );
    expect(loadPersistedDefaultIntents(storage)).toEqual([
      { profileId: 'legacy-a', priorDefaultProfileId: null },
    ]);
  });
});

describe('MoonLadderStudios/MoonMind#4002 save reconciliation', () => {
  function guidedMocks(savedProfile: ProviderProfile) {
    const preset = {
      version: 'provider-profile-create-v1-test',
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: {
        credential_source: { value: 'secret_ref', source: 't', editable: false, lock_reason: null, required: false },
        runtime_materialization_mode: { value: 'api_key_env', source: 't', editable: false, lock_reason: null, required: false },
        secret_refs: { value: {}, source: 't', editable: true, lock_reason: null, required: false },
        volume_ref: { value: null, source: 't', editable: false, lock_reason: null, required: false },
        volume_mount_path: { value: null, source: 't', editable: false, lock_reason: null, required: false },
        max_parallel_runs: { value: 1, source: 't', editable: true, lock_reason: null, required: false },
        cooldown_after_429_seconds: { value: 300, source: 't', editable: true, lock_reason: null, required: false },
        rate_limit_policy: { value: 'backoff', source: 't', editable: true, lock_reason: null, required: false },
        enabled: { value: false, source: 't', editable: false, lock_reason: null, required: false },
        is_default: { value: false, source: 't', editable: true, lock_reason: null, required: false },
        command_behavior: { value: { auth_strategy: 'api_key_env' }, source: 't', editable: false, lock_reason: null, required: false },
        user_tags: { value: [], source: 't', editable: true, lock_reason: null, required: false },
        priority: { value: 100, source: 't', editable: true, lock_reason: null, required: false },
        clear_env_keys: { value: [], source: 't', editable: false, lock_reason: null, required: false },
      },
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    };
    return vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return {
          ok: true,
          json: async () => ({
            version: 'tier-cap-v1-test',
            profile_id: null,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            evidence: { source: 't', credential_generation: null, image_ref: null, observed_at: null, stale: false },
            tier_constraints: { min_count: 1, max_count: null },
            model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [] },
            effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [] },
            diagnostics: [],
          }),
        } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return {
          ok: true,
          json: async () => ({
            version: preset.version,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            supported: true,
            authentication_methods: [
              {
                id: 'api_key',
                label: 'API key',
                setup_action: 'api_key',
                launch_ready_after_setup: true,
                fields: preset.fields,
                secret_roles: [],
                imported_volume: { supported: false, mount_path: null, source: 't', lock_reason: 'no' },
              },
            ],
            diagnostics: [],
          }),
        } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => preset } as Response;
      }
      if (url === '/api/v1/provider-profiles' && init?.method === 'POST') {
        return { ok: true, json: async () => savedProfile } as Response;
      }
      throw new Error(`Unexpected fetch: ${url} ${String((init as RequestInit | undefined)?.method)}`);
    });
  }

  const baseSaved: ProviderProfile = {
    profile_id: 'identity-profile',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'secret_ref',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: false,
    is_default: false,
  };

  it('rejects a mismatched save identity without starting setup for another profile', async () => {
    const fetchSpy = guidedMocks({
      ...baseSaved,
      profile_id: 'different-profile',
    });
    const { onNotice } = renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'identity-profile' } });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: expect.stringContaining('unexpected profile identity'),
      });
    });
    // No setup continuation starts for another profile.
    expect(fetchSpy.mock.calls.some(([url]) => String(url) === '/api/v1/oauth-sessions')).toBe(false);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('treats a lost create acknowledgment as ambiguous and keeps the draft', async () => {
    const preset = {
      version: 'provider-profile-create-v1-test',
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: {},
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    };
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return {
          ok: true,
          json: async () => ({
            version: 'tier-cap-v1-test',
            profile_id: null,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            evidence: { source: 't', credential_generation: null, image_ref: null, observed_at: null, stale: false },
            tier_constraints: { min_count: 1, max_count: null },
            model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [] },
            effort: { supported: true, runtime_default: 'medium', allow_custom: false, application: 'native', options: [] },
            diagnostics: [],
          }),
        } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return {
          ok: true,
          json: async () => ({
            version: preset.version,
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            supported: true,
            authentication_methods: [
              {
                id: 'api_key',
                label: 'API key',
                setup_action: 'api_key',
                launch_ready_after_setup: true,
                fields: preset.fields,
                secret_roles: [],
                imported_volume: { supported: false, mount_path: null, source: 't', lock_reason: 'no' },
              },
            ],
            diagnostics: [],
          }),
        } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => preset } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        // The request may have reached the server; the ack is lost.
        throw new TypeError('Failed to fetch');
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'ambiguous-profile' } });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));

    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: expect.stringContaining('did not confirm'),
      });
    });
    // Ambiguous, not success and not an automatic retry: the draft is kept.
    expect((screen.getByLabelText(/Profile ID/) as HTMLInputElement).value).toBe(
      'ambiguous-profile',
    );
    expect(onNotice).not.toHaveBeenCalledWith(
      expect.objectContaining({ level: 'ok' }),
    );
  });
});

describe('MoonLadderStudios/MoonMind#4002 remediation gaps (R2-R6,R8)', () => {
  const remediationPresetVersion = 'provider-profile-create-v1-test';
  const remediationSavedBase: ProviderProfile = {
    profile_id: 'remediation-base',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'none',
    runtime_materialization_mode: 'api_key_env',
    secret_refs: {},
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: false,
    is_default: false,
    auth_state: 'not_configured',
    disabled_reason: 'missing_credentials',
  };

  function remediationPresetFields() {
    const field = (value: unknown, editable = true) => ({
      value,
      source: 'test',
      editable,
      required: false,
      lock_reason: null,
    });
    return {
      credential_source: field('none', false),
      runtime_materialization_mode: field('api_key_env', false),
      secret_refs: field({}),
      volume_ref: field(null, false),
      volume_mount_path: field(null, false),
      max_parallel_runs: field(1),
      cooldown_after_429_seconds: field(300),
      rate_limit_policy: field('backoff'),
      enabled: field(false, false),
      is_default: field(false),
      command_behavior: field({ auth_strategy: 'api_key_env' }, false),
      user_tags: field([]),
      priority: field(100),
      clear_env_keys: field(['OPENAI_API_KEY'], false),
    };
  }

  function remediationTierCapabilities() {
    return {
      version: 'tier-cap-v1-test',
      profile_id: null,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      evidence: {
        source: 't',
        credential_generation: null,
        image_ref: null,
        observed_at: null,
        stale: false,
      },
      tier_constraints: { min_count: 1, max_count: null },
      model: { runtime_default: 'gpt-5.5', allow_custom: true, options: [] },
      effort: {
        supported: true,
        runtime_default: 'medium',
        allow_custom: false,
        application: 'native',
        options: [],
      },
      diagnostics: [],
    };
  }

  function remediationCreationCapabilities() {
    return {
      version: remediationPresetVersion,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      supported: true,
      authentication_methods: [
        {
          id: 'api_key',
          label: 'API key',
          setup_action: 'api_key',
          launch_ready_after_setup: true,
          fields: remediationPresetFields(),
          secret_roles: [],
          imported_volume: {
            supported: false,
            mount_path: null,
            source: 't',
            lock_reason: 'no',
          },
        },
      ],
      diagnostics: [],
    };
  }

  function remediationPreset() {
    return {
      version: remediationPresetVersion,
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: remediationPresetFields(),
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    };
  }

  async function fillCreateForm(profileId: string) {
    const addProfile = screen.queryByRole('button', { name: 'Add profile' });
    if (addProfile) fireEvent.click(addProfile);
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: profileId } });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
  }

  it('R2: delayed save A reconciles by captured identity while draft B stays untouched', async () => {
    const savedA: ProviderProfile = { ...remediationSavedBase, profile_id: 'delayed-a' };
    let resolvePost: ((response: Response) => void) | null = null;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolvePost = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice, queryClient } = renderProviderProfilesManager();
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    await fillCreateForm('delayed-a');
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.filter(
          ([url, init]) =>
            String(url) === '/api/v1/provider-profiles' &&
            (init as RequestInit | undefined)?.method === 'POST',
        ),
      ).toHaveLength(1);
    });
    // Duplicate submit while pending is suppressed: the action reads Saving….
    expect(screen.getByRole('button', { name: 'Saving…' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Saving…' }));
    expect(
      fetchSpy.mock.calls.filter(
        ([url, init]) =>
          String(url) === '/api/v1/provider-profiles' &&
          (init as RequestInit | undefined)?.method === 'POST',
      ),
    ).toHaveLength(1);
    // Draft B is opened/edited while A is still pending.
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'draft-b' } });
    expect(resolvePost).not.toBeNull();
    resolvePost!({ ok: true, json: async () => savedA } as Response);
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'ok',
        text: expect.stringContaining('delayed-a'),
      });
    });
    // A reconciled by captured identity (create, not update) and B is untouched.
    const okCall = onNotice.mock.calls.find(([arg]) => (arg as { level: string }).level === 'ok');
    expect(String((okCall?.[0] as { text: string }).text)).toContain('saved');
    expect(String((okCall?.[0] as { text: string }).text)).not.toContain('updated');
    expect((screen.getByLabelText(/Profile ID/) as HTMLInputElement).value).toBe('draft-b');
    expect(
      fetchSpy.mock.calls.filter(
        ([url, init]) =>
          String(url) === '/api/v1/provider-profiles' &&
          (init as RequestInit | undefined)?.method === 'POST',
      ),
    ).toHaveLength(1);
    expect(invalidateSpy).toHaveBeenCalled();
  });

  it('R3: next creation after a custom-tier save uses genuine defaults and preserves pending edits', async () => {
    const savedCustom: ProviderProfile = { ...remediationSavedBase, profile_id: 'custom-tier-save' };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedCustom } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManager();
    await fillCreateForm('custom-tier-save');
    // Author a second custom tier before saving.
    fireEvent.click(screen.getByLabelText('Duplicate Tier 1 as new last tier'));
    expect(screen.getByLabelText('Tier 2 label')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'ok',
        text: expect.stringContaining('custom-tier-save'),
      });
    });
    // The next form is genuinely new: identity cleared, one default tier, no Tier 2.
    expect((screen.getByLabelText(/Profile ID/) as HTMLInputElement).value).toBe('');
    expect(screen.queryByLabelText('Tier 2 label')).toBeNull();
    expect(screen.getByLabelText('Tier 1 label')).toBeTruthy();
    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(false);
    expect(fetchSpy.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST')).toHaveLength(1);
  });

  it('R4: confirmed create followed by setup failure keeps same-profile retry with no second create POST', async () => {
    const savedRetry: ProviderProfile = { ...remediationSavedBase, profile_id: 'retry-profile' };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedRetry } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/retry-profile/credentials/api-key' &&
        (init as RequestInit | undefined)?.method === 'POST'
      ) {
        return { ok: false, json: async () => ({ detail: 'Invalid API key.' }) } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager();
    await fillCreateForm('retry-profile');
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    // Same-profile guided enrollment opens for the exact saved identity.
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-retry-test' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));
    // Setup failure offers a same-profile retry, never a second create POST.
    expect(await screen.findByRole('button', { name: 'Return to API key paste' })).toBeTruthy();
    expect(
      screen.getByRole('dialog', { name: 'OpenAI API key enrollment for retry-profile' }),
    ).toBeTruthy();
    expect(
      fetchSpy.mock.calls.filter(
        ([url, init]) =>
          String(url) === '/api/v1/provider-profiles' &&
          (init as RequestInit | undefined)?.method === 'POST',
      ),
    ).toHaveLength(1);
  });

  it('R4: lost acknowledgment never overwrites an independently created conflicting profile', async () => {
    const conflicting: ProviderProfile = {
      ...remediationSavedBase,
      profile_id: 'conflict-profile',
      provider_id: 'openai',
      account_label: 'independently created',
    };
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        throw new TypeError('Failed to fetch');
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice, queryClient } = renderProviderProfilesManagerWithQuery([conflicting]);
    await fillCreateForm('conflict-profile');
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: expect.stringContaining('did not confirm'),
      });
    });
    // Safe draft values kept; the independently created row is not overwritten.
    expect((screen.getByLabelText(/Profile ID/) as HTMLInputElement).value).toBe('conflict-profile');
    const cached = queryClient.getQueryData<ProviderProfile[]>(PROVIDER_PROFILE_QUERY_KEY) ?? [];
    expect(cached).toHaveLength(1);
    expect(cached[0]?.account_label).toBe('independently created');
    expect(onNotice).not.toHaveBeenCalledWith(expect.objectContaining({ level: 'ok' }));
  });

  it('R5: closing the Claude drawer mid-commit still reconciles the cache without cross-profile mutation', async () => {
    const claudeProfile: ProviderProfile = {
      profile_id: 'claude-anthropic',
      runtime_id: 'claude_code',
      provider_id: 'anthropic',
      credential_source: 'oauth_volume',
      runtime_materialization_mode: 'oauth_home',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: false,
      is_default: false,
      account_label: 'Claude Anthropic OAuth',
      auth_state: 'not_configured',
      disabled_reason: 'missing_credentials',
      command_behavior: {
        auth_strategy: 'claude_credential_methods',
        auth_state: 'not_connected',
        auth_actions: ['connect_oauth', 'use_api_key'],
        auth_status_label: 'Claude credentials not connected',
      },
    };
    const secondClaudeProfile: ProviderProfile = { ...claudeProfile, profile_id: 'claude-anthropic-secondary' };
    let resolveCommit: ((response: Response) => void) | null = null;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolveCommit = resolve;
        }),
    );
    const { onNotice, queryClient } = renderProviderProfilesManager([claudeProfile, secondClaudeProfile]);
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    fireEvent.click(profileAction('Use Anthropic API key', 'claude-anthropic'));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('Anthropic API key'), { target: { value: 'sk-ant-close-test' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save Anthropic API key' }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/claude-anthropic/manual-auth/commit',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    // Close the drawer mid-commit, then let the commit succeed.
    fireEvent.click(screen.getByRole('button', { name: 'Cancel API key enrollment' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(resolveCommit).not.toBeNull();
    resolveCommit!({
      ok: true,
      json: async () => ({
        status: 'ready',
        status_label: 'Anthropic API key ready',
        readiness: { connected: true },
      }),
    } as Response);
    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalled();
    });
    // Committed-profile cache reconciles even with the drawer closed; nothing
    // reopens, nothing is misreported as cancelled, and no cross-profile panel
    // is mutated with this profile's outcome.
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText('Anthropic API key ready')).toBeNull();
    expect(onNotice).not.toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining('cancelled') }),
    );
    fireEvent.click(
      profileAction('Use Anthropic API key', 'claude-anthropic-secondary'),
    );
    expect(
      screen.getByRole('dialog', {
        name: 'Anthropic API key enrollment for claude-anthropic-secondary',
      }),
    ).toBeTruthy();
    expect(screen.queryByText('Anthropic API key ready')).toBeNull();
  });

  it('R5: closing the OpenCode drawer mid-commit still reconciles without misreporting cancellation', async () => {
    const savedEnrollment: ProviderProfile = { ...remediationSavedBase, profile_id: 'drawer-profile' };
    let resolveCredentials: ((response: Response) => void) | null = null;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedEnrollment } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/drawer-profile/credentials/api-key' &&
        (init as RequestInit | undefined)?.method === 'POST'
      ) {
        return new Promise<Response>((resolve) => {
          resolveCredentials = resolve;
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice, queryClient } = renderProviderProfilesManager();
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
    await fillCreateForm('drawer-profile');
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-drawer-test' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/provider-profiles/drawer-profile/credentials/api-key',
        expect.objectContaining({ method: 'POST' }),
      );
    });
    fireEvent.click(screen.getByRole('button', { name: 'Cancel API key enrollment' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(resolveCredentials).not.toBeNull();
    resolveCredentials!({
      ok: true,
      json: async () => ({
        status: 'ready',
        status_label: 'OpenAI API key ready',
        readiness: { connected: true },
      }),
    } as Response);
    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalled();
    });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(onNotice).not.toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining('cancelled') }),
    );
  });

  it('R6: failed default PATCH keeps truthful pending state with an explicit retry remedy', async () => {
    window.localStorage.clear();
    const savedDefault: ProviderProfile = { ...remediationSavedBase, profile_id: 'default-fail-profile' };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedDefault } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/default-fail-profile/credentials/api-key' &&
        (init as RequestInit | undefined)?.method === 'POST'
      ) {
        return {
          ok: true,
          json: async () => ({
            status: 'ready',
            status_label: 'OpenAI API key ready',
            readiness: { connected: true },
          }),
        } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/default-fail-profile' &&
        (init as RequestInit | undefined)?.method === 'PATCH'
      ) {
        return { ok: false, json: async () => ({ detail: 'Default assignment failed.' }) } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManager();
    await fillCreateForm('default-fail-profile');
    fireEvent.click(screen.getByLabelText('Preferred profile'));
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-default-fail' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));
    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(
          ([url, init]) =>
            String(url) === '/api/v1/provider-profiles/default-fail-profile' &&
            (init as RequestInit | undefined)?.method === 'PATCH',
        ),
      ).toBe(true);
    });
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: expect.stringContaining('was not applied'),
      });
    });
    // Truthful pending state: the intent survives the failure with a retry remedy.
    expect(
      loadPersistedDefaultIntents(window.localStorage).map((intent) => intent.profileId),
    ).toContain('default-fail-profile');
    const failureCall = onNotice.mock.calls
      .map(([arg]) => arg as { level: string; text: string } | null)
      .find((arg) => arg !== null && arg.level === 'error' && arg.text.includes('was not applied'));
    expect(failureCall?.text).toContain('checkbox in the saved profile editor');
    expect(onNotice).not.toHaveBeenCalledWith({
      level: 'ok',
      text: expect.stringContaining('is now preferred for'),
    });
    window.localStorage.clear();
  });

  it('R6: a pre-existing default is replaced, not mistaken for a newer choice', async () => {
    window.localStorage.clear();
    const savedNewer: ProviderProfile = { ...remediationSavedBase, profile_id: 'newer-intent-profile' };
    const currentDefault: ProviderProfile = {
      ...remediationSavedBase,
      profile_id: 'operator-default',
      is_default: true,
    };
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedNewer } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/newer-intent-profile/credentials/api-key' &&
        (init as RequestInit | undefined)?.method === 'POST'
      ) {
        return {
          ok: true,
          json: async () => ({
            status: 'ready',
            status_label: 'OpenAI API key ready',
            readiness: { connected: true },
          }),
        } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/newer-intent-profile' &&
        (init as RequestInit | undefined)?.method === 'PATCH'
      ) {
        return { ok: true, json: async () => ({ ...savedNewer, is_default: true }) } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManagerWithQuery([currentDefault, savedNewer]);
    await fillCreateForm('newer-intent-profile');
    fireEvent.click(screen.getByLabelText('Preferred profile'));
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-newer-intent' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));
    // The default observed at submission is the intent's replacement target.
    await waitFor(() => {
      expect(
        fetchSpy.mock.calls.some(
          ([url, init]) =>
            String(url) === '/api/v1/provider-profiles/newer-intent-profile' &&
            (init as RequestInit | undefined)?.method === 'PATCH',
        ),
      ).toBe(true);
    });
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'ok',
        text: expect.stringContaining('is now preferred for'),
      });
    });
    // The intent's own notice owns the final slot: no enrollment notice on top.
    expect(onNotice).not.toHaveBeenCalledWith({
      level: 'ok',
      text: expect.stringContaining('enrollment completed'),
    });
    const cached = window.localStorage.getItem(PENDING_DEFAULT_INTENT_STORAGE_KEY) ?? '';
    expect(cached).not.toContain('newer-intent-profile');
    window.localStorage.clear();
  });

  it('R6: a genuinely newer default is never silently undone', async () => {
    window.localStorage.clear();
    const savedNewer: ProviderProfile = { ...remediationSavedBase, profile_id: 'newer-intent-profile' };
    const currentDefault: ProviderProfile = {
      ...remediationSavedBase,
      profile_id: 'operator-default',
      is_default: true,
    };
    const thirdProfile: ProviderProfile = {
      ...remediationSavedBase,
      profile_id: 'third-profile',
      is_default: false,
    };
    // A stale page-local intent from before this run: reload performs no
    // silent PATCH on mount.
    window.localStorage.setItem(
      PENDING_DEFAULT_INTENT_STORAGE_KEY,
      JSON.stringify(['newer-intent-profile']),
    );
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return { ok: true, json: async () => savedNewer } as Response;
      }
      if (
        url === '/api/v1/provider-profiles/newer-intent-profile/credentials/api-key' &&
        (init as RequestInit | undefined)?.method === 'POST'
      ) {
        return {
          ok: true,
          json: async () => ({
            status: 'ready',
            status_label: 'OpenAI API key ready',
            readiness: { connected: true },
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice, queryClient } = renderProviderProfilesManagerWithQuery([
      currentDefault,
      savedNewer,
      thirdProfile,
    ]);
    // Reload with a stale pending intent performs no silent PATCH on mount.
    expect(
      fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PATCH'),
    ).toBe(false);
    await fillCreateForm('newer-intent-profile');
    fireEvent.click(screen.getByLabelText('Preferred profile'));
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenAI API key'), { target: { value: 'sk-newer-intent' } });
    // While setup is pending the operator explicitly defaults another profile.
    queryClient.setQueryData<ProviderProfile[]>(PROVIDER_PROFILE_QUERY_KEY, [
      { ...currentDefault, is_default: false },
      savedNewer,
      { ...thirdProfile, is_default: true },
    ]);
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenAI API key' }));
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: expect.stringContaining('is now preferred'),
      });
    });
    const blockedCall = onNotice.mock.calls
      .map(([arg]) => arg as { level: string; text: string } | null)
      .find((arg) => arg !== null && arg.level === 'error' && arg.text.includes('is now preferred'));
    expect(blockedCall?.text).toContain('third-profile');
    // The newer operator choice wins: no PATCH against it, intent cleared, never undone.
    expect(
      fetchSpy.mock.calls.some(
        ([url, init]) =>
          String(url) === '/api/v1/provider-profiles/newer-intent-profile' &&
          (init as RequestInit | undefined)?.method === 'PATCH',
      ),
    ).toBe(false);
    const cached = (window.localStorage.getItem(PENDING_DEFAULT_INTENT_STORAGE_KEY) ?? '');
    expect(cached).not.toContain('newer-intent-profile');
    window.localStorage.clear();
  });

  it('R8: opening and canceling a reset preview mutates nothing', async () => {
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return { ok: true, json: async () => remediationCreationCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => remediationPreset() } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManager();
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-test loaded/);
    fireEvent.click(screen.getByLabelText('Show advanced options'));
    const cooldown = screen.getByLabelText(/Cooldown after 429/) as HTMLInputElement;
    fireEvent.change(cooldown, { target: { value: '900' } });
    expect(cooldown.value).toBe('900');
    fireEvent.click(screen.getByText('Reset advanced options to recommended'));
    expect(screen.getByText(/Preview — recommended values will replace draft overrides/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    // Cancel leaves every authored value and disclosure choice intact.
    expect((screen.getByLabelText(/Cooldown after 429/) as HTMLInputElement).value).toBe('900');
    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByText(/Preview — recommended values will replace draft overrides/)).toBeNull();
    expect(onNotice).not.toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringContaining('reset to recommended') }),
    );
  });

  it('R8: preset-version conflict preserves authored values for review without a second POST', async () => {
    const field = (value: unknown, editable = true) => ({
      value,
      source: 'test_policy',
      editable,
      required: false,
      lock_reason: editable ? null : 'Backend controlled.',
    });
    const makePreset = (version: string, cooldown: number) => ({
      version,
      supported: true,
      runtime_id: 'codex_cli',
      provider_id: 'openai',
      authentication_method: 'api_key',
      fields: {
        credential_source: field('none', false),
        runtime_materialization_mode: field('api_key_env', false),
        secret_refs: field({}),
        volume_ref: field(null, false),
        volume_mount_path: field(null, false),
        max_parallel_runs: field(1),
        cooldown_after_429_seconds: field(cooldown),
        rate_limit_policy: field('backoff'),
        enabled: field(false, false),
        is_default: field(false),
        command_behavior: field({ auth_strategy: 'api_key_env' }, false),
        user_tags: field([]),
        priority: field(100),
        clear_env_keys: field(['MINIMAX_API_KEY'], false),
      },
      diagnostics: [],
      manual_creation_allowed: false,
      required_manual_fields: [],
    });
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
        return { ok: true, json: async () => remediationTierCapabilities() } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
        return {
          ok: true,
          json: async () => ({
            version: 'provider-profile-create-v1-old',
            runtime_id: 'codex_cli',
            provider_id: 'openai',
            supported: true,
            authentication_methods: [
              {
                id: 'api_key',
                label: 'API key',
                setup_action: 'api_key',
                launch_ready_after_setup: true,
                fields: makePreset('provider-profile-create-v1-old', 300).fields,
                secret_roles: [],
                imported_volume: { supported: false, mount_path: null, source: 'test_policy', lock_reason: 'no' },
              },
            ],
            diagnostics: [],
          }),
        } as Response;
      }
      if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
        return { ok: true, json: async () => makePreset('provider-profile-create-v1-current', 600) } as Response;
      }
      if (url === '/api/v1/provider-profiles' && (init as RequestInit | undefined)?.method === 'POST') {
        return jsonErrorResponse(409, {
          detail: {
            code: 'provider_profile_creation_preset_version_mismatch',
            message: 'The preset changed.',
          },
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    const { onNotice } = renderProviderProfilesManager();
    fireEvent.change(screen.getByLabelText(/Profile ID/), { target: { value: 'conflict-review-profile' } });
    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.click(await screen.findByLabelText('API key'));
    await screen.findByText(/Backend preset provider-profile-create-v1-current loaded/);
    fireEvent.click(screen.getByRole('button', { name: 'Create and connect' }));
    await waitFor(() => {
      expect(onNotice).toHaveBeenCalledWith({
        level: 'error',
        text: 'The creation policy changed. Reloading the current preset for review.',
      });
    });
    // Authored identity is preserved for review; the conflict triggers exactly one POST.
    expect((screen.getByLabelText(/Profile ID/) as HTMLInputElement).value).toBe('conflict-review-profile');
    expect(fetchSpy.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST')).toHaveLength(1);
    expect(onNotice).not.toHaveBeenCalledWith(expect.objectContaining({ level: 'ok' }));
  });
});

describe('OpenCode enrollment validation progress', () => {
  const opencodeApiKeyCapabilities = {
    version: 'provider-profile-creation-v1',
    runtime_id: 'opencode',
    provider_id: 'opencode-go',
    supported: true,
    authentication_methods: [
      {
        id: 'api_key',
        label: 'API key',
        setup_action: 'api_key',
        launch_ready_after_setup: true,
        fields: {
          credential_source: {
            value: 'secret_ref',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'Guided API-key setup owns the credential source.',
          },
          runtime_materialization_mode: {
            value: 'composite',
            source: 'runtime_provider_strategy',
            editable: false,
            lock_reason: 'Guided API-key setup owns runtime materialization.',
          },
        },
        secret_roles: [
          {
            role: 'opencode_api_key',
            label: 'OpenCode API key',
            required: true,
            compatible_schemes: ['db', 'env'],
          },
        ],
        imported_volume: {
          supported: false,
          mount_path: null,
          source: 'runtime_provider_strategy',
          lock_reason: 'API-key setup does not use a credential volume.',
        },
      },
    ],
    diagnostics: [],
  };

  function opencodeSavedProfile(profileId: string): ProviderProfile {
    return {
      profile_id: profileId,
      runtime_id: 'opencode',
      provider_id: 'opencode-go',
      provider_label: 'OpenCode Go',
      credential_source: 'secret_ref',
      runtime_materialization_mode: 'composite',
      secret_refs: {},
      max_parallel_runs: 1,
      cooldown_after_429_seconds: 300,
      rate_limit_policy: 'backoff',
      enabled: true,
      auth_state: 'connected',
      creation_capabilities: opencodeApiKeyCapabilities,
    } as ProviderProfile;
  }

  function abortableHang(init?: RequestInit): Promise<Response> {
    return new Promise<Response>((_resolve, reject) => {
      const signal = init?.signal as AbortSignal | null | undefined;
      if (signal?.aborted) {
        reject(new DOMException('Aborted', 'AbortError'));
        return;
      }
      signal?.addEventListener('abort', () => {
        reject(new DOMException('Aborted', 'AbortError'));
      });
    });
  }

  async function openOpencodePaste(profileId: string) {
    fireEvent.click(profileAction('Use OpenCode API key', profileId));
    fireEvent.click(screen.getByRole('button', { name: 'Continue to API key paste' }));
    fireEvent.change(screen.getByLabelText('OpenCode API key'), { target: { value: 'test-opencode-key' } });
    fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenCode API key' }));
  }

  it('cancelling validation aborts the request and returns to paste', async () => {
    const profileId = 'opencode-cancel-profile';
    let requestSignal: AbortSignal | null | undefined;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === `/api/v1/provider-profiles/${profileId}/credentials/api-key`) {
        requestSignal = (init as RequestInit | undefined)?.signal as AbortSignal;
        return abortableHang(init as RequestInit | undefined);
      }
      if (url.startsWith(`/api/v1/provider-profiles/${profileId}/credential-maintenance-status`)) {
        return { ok: true, json: async () => ({ known: false }) } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([opencodeSavedProfile(profileId)]);
    await openOpencodePaste(profileId);
    expect(await screen.findByText(/Processing OpenCode API key enrollment/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel validation' }));
    expect(requestSignal?.aborted).toBe(true);
    expect(await screen.findByRole('button', { name: 'Return to API key paste' })).toBeTruthy();
    expect(screen.getByText(/cancelled before completing/)).toBeTruthy();
    const credentialCall = fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/credentials/api-key'));
    expect((credentialCall?.[1] as RequestInit | undefined)?.headers).toMatchObject({
      'Idempotency-Key': expect.any(String),
    });
  });

  it('timed-out validation surfaces a retryable failure that keeps the request identity', async () => {
    vi.useFakeTimers();
    const profileId = 'opencode-timeout-profile';
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === `/api/v1/provider-profiles/${profileId}/credentials/api-key`) {
        return abortableHang(init as RequestInit | undefined);
      }
      if (url.startsWith(`/api/v1/provider-profiles/${profileId}/credential-maintenance-status`)) {
        return { ok: true, json: async () => ({ known: false }) } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    try {
      renderProviderProfilesManager([opencodeSavedProfile(profileId)]);
      await openOpencodePaste(profileId);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(screen.getByText(/Processing OpenCode API key enrollment/)).toBeTruthy();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ENROLLMENT_REQUEST_TIMEOUT_MS + 1000);
      });
      expect(screen.getByRole('button', { name: 'Return to API key paste' })).toBeTruthy();
      expect(screen.getByText(/timed out.*safe to retry/)).toBeTruthy();
      const credentialCalls = fetchSpy.mock.calls.filter(([url]) => String(url).endsWith('/credentials/api-key'));
      expect(credentialCalls).toHaveLength(1);
      const requestKey = ((credentialCalls[0]?.[1] as RequestInit | undefined)?.headers as Record<string, string> | undefined)?.['Idempotency-Key'];
      expect(requestKey).toEqual(expect.any(String));
      // Retrying reuses the same deterministic request identity.
      fireEvent.click(screen.getByRole('button', { name: 'Return to API key paste' }));
      fireEvent.change(screen.getByLabelText('OpenCode API key'), { target: { value: 'test-opencode-key' } });
      fireEvent.click(screen.getByRole('button', { name: 'Validate and save OpenCode API key' }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      const retryCalls = fetchSpy.mock.calls.filter(([url]) => String(url).endsWith('/credentials/api-key'));
      expect(retryCalls).toHaveLength(2);
      expect(((retryCalls[1]?.[1] as RequestInit | undefined)?.headers as Record<string, string> | undefined)?.['Idempotency-Key']).toBe(requestKey);
    } finally {
      vi.useRealTimers();
    }
  });

  it('queued maintenance status is shown while validating', async () => {
    const profileId = 'opencode-queued-profile';
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === `/api/v1/provider-profiles/${profileId}/credentials/api-key`) {
        return abortableHang(init as RequestInit | undefined);
      }
      if (url.startsWith(`/api/v1/provider-profiles/${profileId}/credential-maintenance-status`)) {
        return {
          ok: true,
          json: async () => ({
            profile_id: profileId,
            runtime_id: 'opencode',
            known: true,
            exclusive_maintenance_waiters: 2,
            waiter_position: 2,
            lease_held: false,
            execution_lease_count: 1,
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([opencodeSavedProfile(profileId)]);
    await openOpencodePaste(profileId);
    expect(await screen.findByText(/position 2 of 2/)).toBeTruthy();
    const credentialCall = fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/credentials/api-key'));
    const statusCall = fetchSpy.mock.calls.find(([url]) => String(url).includes('/credential-maintenance-status'));
    const requestKey = ((credentialCall?.[1] as RequestInit | undefined)?.headers as Record<string, string> | undefined)?.['Idempotency-Key'];
    expect(requestKey).toEqual(expect.any(String));
    expect(String(statusCall?.[0])).toContain(`idempotency_key=${requestKey}`);
  });

  it('drain wait is shown when a consumer holds the profile', async () => {
    const profileId = 'opencode-draining-profile';
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === `/api/v1/provider-profiles/${profileId}/credentials/api-key`) {
        return abortableHang(init as RequestInit | undefined);
      }
      if (url.startsWith(`/api/v1/provider-profiles/${profileId}/credential-maintenance-status`)) {
        return {
          ok: true,
          json: async () => ({
            profile_id: profileId,
            runtime_id: 'opencode',
            known: true,
            exclusive_maintenance_waiters: 0,
            waiter_position: null,
            lease_held: false,
            execution_lease_count: 1,
          }),
        } as Response;
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    renderProviderProfilesManager([opencodeSavedProfile(profileId)]);
    await openOpencodePaste(profileId);
    expect(await screen.findByText(/running workflow is using this profile/)).toBeTruthy();
  });
});

describe('suggestProfileId', () => {
  it('joins canonical runtime and provider IDs with a normalized account label', () => {
    expect(suggestProfileId('codex_cli', 'openai', 'Team Account', 128)).toBe(
      'codex_cli-openai-team-account',
    );
    expect(suggestProfileId('opencode', 'opencode-go', '  Équipe #2 ', 128)).toBe(
      'opencode-opencode-go-equipe-2',
    );
  });

  it('still suggests from runtime and provider when the account label is empty or unusable', () => {
    expect(suggestProfileId('claude_code', 'anthropic', '', 128)).toBe('claude_code-anthropic');
    expect(suggestProfileId('claude_code', 'anthropic', '!!!', 128)).toBe('claude_code-anthropic');
  });

  it('suggests nothing until both canonical IDs are chosen', () => {
    expect(suggestProfileId('codex_cli', '', 'Team', 128)).toBe('');
    expect(suggestProfileId('', 'openai', 'Team', 128)).toBe('');
  });

  it('respects the backend length limit without a dangling separator', () => {
    const suggestion = suggestProfileId('codex_cli', 'openai', 'a'.repeat(200), 20);
    expect(suggestion).toBe('codex_cli-openai-aaa');
    expect(suggestProfileId('codex_cli', 'openai', 'team', 17)).toBe('codex_cli-openai');
  });
});

describe('MoonLadderStudios/MoonMind#4001 backend Harness/Provider choices and Profile ID suggestion', () => {
  const harnessSelect = () => screen.getByLabelText('Harness') as HTMLSelectElement;
  const providerSelect = () => screen.getByLabelText('Provider') as HTMLSelectElement;
  const profileIdInput = () => screen.getByLabelText(/Profile ID/) as HTMLInputElement;
  const optionLabels = (select: HTMLSelectElement) =>
    Array.from(select.options)
      .filter((option) => option.value !== '')
      .map((option) => [option.value, option.textContent]);

  const codexOpenAiCapabilities = {
    version: 'provider-profile-creation-v1',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    supported: true,
    authentication_methods: [
      {
        id: 'api_key',
        label: 'API key',
        setup_action: 'api_key',
        launch_ready_after_setup: true,
        fields: {
          credential_source: { value: 'secret_ref', source: 'runtime_provider_strategy', editable: false, lock_reason: 'Locked.' },
          runtime_materialization_mode: { value: 'api_key_env', source: 'runtime_provider_strategy', editable: false, lock_reason: 'Locked.' },
        },
        secret_roles: [{ role: 'openai_api_key', label: 'OpenAI API key', required: true, compatible_schemes: ['db'] }],
        imported_volume: { supported: false, mount_path: null, source: 'runtime_provider_strategy', lock_reason: 'Not used.' },
      },
    ],
    diagnostics: [],
  };

  function identityFetch(
    url: string,
    init?: RequestInit,
    onCreate?: (payload: Record<string, unknown>) => Response,
  ): Response {
    if (url === '/api/v1/provider-profiles/creation-choices') {
      return { ok: true, json: async () => TEST_CREATION_CHOICES } as Response;
    }
    if (url.startsWith('/api/v1/provider-profiles/creation-capabilities?')) {
      const params = new URL(url, 'https://moonmind.test').searchParams;
      return {
        ok: true,
        json: async () => ({
          ...codexOpenAiCapabilities,
          runtime_id: params.get('runtime_id'),
          provider_id: params.get('provider_id'),
        }),
      } as Response;
    }
    if (url.startsWith('/api/v1/provider-profiles/capabilities?')) {
      return { ok: false, json: async () => ({ detail: 'Model choices unavailable in test.' }) } as Response;
    }
    if (url.startsWith('/api/v1/provider-profiles/creation-preset?')) {
      const params = new URL(url, 'https://moonmind.test').searchParams;
      return {
        ok: true,
        json: async () => ({
          version: 'provider-profile-creation-v1',
          supported: true,
          runtime_id: params.get('runtime_id'),
          provider_id: params.get('provider_id'),
          authentication_method: params.get('authentication_method'),
          fields: {},
          diagnostics: [],
          manual_creation_allowed: false,
          required_manual_fields: [],
        }),
      } as Response;
    }
    if (url === '/api/v1/provider-profiles' && init?.method === 'POST' && onCreate) {
      return onCreate(JSON.parse(String(init.body)) as Record<string, unknown>);
    }
    throw new Error(`Unexpected fetch: ${url}`);
  }

  function renderFirstProfileForm() {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <ProviderProfilesManager
          profiles={[]}
          secretSlugs={[]}
          onNotice={vi.fn()}
          queryClient={queryClient}
          defaultTaskModelByRuntime={{}}
        />
      </QueryClientProvider>,
    );
    return queryClient;
  }

  it('offers backend Harness/Provider choices for the first profile and submits canonical IDs', async () => {
    let createPayload: Record<string, unknown> | null = null;
    const fetchSpy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) =>
      identityFetch(String(input), init, (payload) => {
        createPayload = payload;
        return { ok: false, json: async () => ({ detail: 'Stop after capturing the request.' }) } as Response;
      }),
    );
    renderFirstProfileForm();

    await waitFor(() => expect(optionLabels(harnessSelect())).toHaveLength(3));
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/v1/provider-profiles/creation-choices',
      expect.anything(),
    );
    expect(screen.queryByLabelText(/Runtime ID/)).toBeNull();
    expect(optionLabels(harnessSelect())).toEqual([
      ['codex_cli', 'Codex CLI'],
      ['claude_code', 'Claude Code'],
      ['opencode', 'OpenCode'],
    ]);
    expect(providerSelect().disabled).toBe(true);

    fireEvent.change(harnessSelect(), { target: { value: 'claude_code' } });
    expect(optionLabels(providerSelect())).toEqual([
      ['anthropic', 'Anthropic'],
      ['minimax', 'MiniMax'],
    ]);

    fireEvent.change(harnessSelect(), { target: { value: 'codex_cli' } });
    fireEvent.change(providerSelect(), { target: { value: 'openai' } });
    expect(profileIdInput().value).toBe('codex_cli-openai');
    fireEvent.change(screen.getByLabelText(/Account label/), { target: { value: 'Team Account' } });
    expect(profileIdInput().value).toBe('codex_cli-openai-team-account');

    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    fireEvent.click(screen.getByRole('button', { name: /Create/ }));
    await waitFor(() => expect(createPayload).not.toBeNull());
    expect(createPayload).toEqual(
      expect.objectContaining({
        profile_id: 'codex_cli-openai-team-account',
        runtime_id: 'codex_cli',
        provider_id: 'openai',
        account_label: 'Team Account',
      }),
    );
  });

  it('clears a Provider the new Harness does not offer and keeps a compatible one', async () => {
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => identityFetch(String(input), init));
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'minimax');
    fireEvent.change(harnessSelect(), { target: { value: 'claude_code' } });
    expect(providerSelect().value).toBe('minimax');

    fireEvent.change(providerSelect(), { target: { value: 'anthropic' } });
    fireEvent.change(harnessSelect(), { target: { value: 'codex_cli' } });
    expect(providerSelect().value).toBe('');
    expect(profileIdInput().value).toBe('');
  });

  it('accepts a custom provider only where the backend advertises it', async () => {
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => identityFetch(String(input), init));
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    expect(within(providerSelect()).queryByRole('option', { name: 'Other provider…' })).toBeNull();
    expect(screen.queryByLabelText('Custom provider ID')).toBeNull();

    fireEvent.change(harnessSelect(), { target: { value: 'opencode' } });
    fireEvent.change(providerSelect(), { target: { value: '__custom_provider__' } });
    fireEvent.change(screen.getByLabelText('Custom provider ID'), { target: { value: 'groq' } });
    expect(profileIdInput().value).toBe('opencode-groq');
  });

  it('stops updating an edited or cleared suggestion until Use suggested ID is chosen', async () => {
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => identityFetch(String(input), init));
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    expect(profileIdInput().value).toBe('codex_cli-openai');
    expect(screen.queryByRole('button', { name: 'Use suggested ID' })).toBeNull();

    fireEvent.change(profileIdInput(), { target: { value: 'my-codex' } });
    fireEvent.change(screen.getByLabelText(/Account label/), { target: { value: 'Ops' } });
    expect(profileIdInput().value).toBe('my-codex');

    fireEvent.change(profileIdInput(), { target: { value: '' } });
    fireEvent.change(providerSelect(), { target: { value: 'minimax' } });
    // Capability and preset responses for the new identity never restore an ID.
    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    expect(profileIdInput().value).toBe('');

    fireEvent.click(screen.getByRole('button', { name: 'Use suggested ID' }));
    expect(profileIdInput().value).toBe('codex_cli-minimax-ops');
    fireEvent.change(screen.getByLabelText(/Account label/), { target: { value: 'Platform' } });
    expect(profileIdInput().value).toBe('codex_cli-minimax-platform');
  });

  it('keeps the draft and focuses Profile ID on an ID conflict without retrying or suffixing', async () => {
    let createRequests = 0;
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) =>
      identityFetch(String(input), init, () => {
        createRequests += 1;
        return jsonErrorResponse(409, {
          detail: {
            code: 'provider_profile_id_conflict',
            field: 'profile_id',
            message: 'Profile already exists',
          },
        });
      }),
    );
    renderProviderProfilesManager();

    await chooseHarnessAndProvider('codex_cli', 'openai');
    fireEvent.change(screen.getByLabelText(/Account label/), { target: { value: 'Team' } });
    await screen.findByText(/Backend preset provider-profile-creation-v1 loaded/);
    fireEvent.click(screen.getByRole('button', { name: /Create/ }));

    await waitFor(() => expect(document.activeElement).toBe(profileIdInput()));
    expect(createRequests).toBe(1);
    expect(profileIdInput().value).toBe('codex_cli-openai-team');
    expect((screen.getByLabelText(/Account label/) as HTMLInputElement).value).toBe('Team');
    expect(harnessSelect().value).toBe('codex_cli');
    expect(providerSelect().value).toBe('openai');
    expect((screen.getByLabelText('Show advanced options') as HTMLInputElement).checked).toBe(false);
  });

  it('explains a choice failure, keeps the draft, and offers retry instead of free text', async () => {
    let choiceRequests = 0;
    vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === '/api/v1/provider-profiles/creation-choices') {
        choiceRequests += 1;
        if (choiceRequests === 1) {
          return jsonErrorResponse(503, { detail: 'Choices backend unavailable.' });
        }
      }
      return identityFetch(url, init);
    });
    renderFirstProfileForm();

    fireEvent.change(profileIdInput(), { target: { value: 'authored-id' } });
    expect(await screen.findByText(/Choices backend unavailable\./)).toBeTruthy();
    expect(harnessSelect().disabled).toBe(true);
    expect(screen.queryByLabelText(/Runtime ID/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Retry loading choices' }));
    await waitFor(() => expect(harnessSelect().disabled).toBe(false));
    expect(profileIdInput().value).toBe('authored-id');
  });
});

describe('Provider Profile row actions menu', () => {
  const menuProfile: ProviderProfile = {
    profile_id: 'codex-menu',
    runtime_id: 'codex_cli',
    provider_id: 'openai',
    credential_source: 'oauth_volume',
    runtime_materialization_mode: 'oauth_home',
    secret_refs: {},
    volume_ref: 'codex_auth_volume',
    volume_mount_path: '/home/app/.codex',
    max_parallel_runs: 1,
    cooldown_after_429_seconds: 300,
    rate_limit_policy: 'backoff',
    enabled: true,
    is_default: false,
    auth_state: 'connected',
    disabled_reason: null,
  };

  function trigger(): HTMLElement {
    return screen.getByRole('button', { name: 'Actions for codex-menu' });
  }

  it('lists the row actions behind one ellipsis trigger', () => {
    renderProviderProfilesManager([menuProfile]);
    const row = screen.getByText('codex-menu', { selector: 'td *' }).closest('tr')!;
    expect(within(row).getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual([
      'Show details for codex-menu',
      'Actions for codex-menu',
    ]);
    expect(trigger().getAttribute('aria-haspopup')).toBe('menu');
    expect(trigger().getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(trigger());
    const menu = screen.getByRole('menu', { name: 'codex-menu actions' });
    expect(within(menu).getAllByRole('menuitem').map((item) => item.getAttribute('aria-label'))).toEqual([
      'OAuth',
      'Use OpenAI API key',
      'Edit',
      'Disable',
      'Delete',
    ]);
  });

  it('supports keyboard opening, arrow navigation, and Escape with focus returned to the trigger', async () => {
    renderProviderProfilesManager([menuProfile]);
    trigger().focus();
    fireEvent.keyDown(trigger(), { key: 'ArrowDown' });
    const menu = screen.getByRole('menu', { name: 'codex-menu actions' });
    await waitFor(() => expect(document.activeElement).toBe(within(menu).getByRole('menuitem', { name: 'OAuth' })));

    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(within(menu).getByRole('menuitem', { name: 'Use OpenAI API key' }));
    fireEvent.keyDown(menu, { key: 'ArrowUp' });
    expect(document.activeElement).toBe(within(menu).getByRole('menuitem', { name: 'OAuth' }));

    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(screen.queryByRole('menu', { name: 'codex-menu actions' })).toBeNull();
    expect(document.activeElement).toBe(trigger());
  });

  it('closes on an outside pointer press without running an action', () => {
    const fetchSpy = vi.spyOn(window, 'fetch');
    renderProviderProfilesManager([menuProfile]);
    fireEvent.click(trigger());
    expect(screen.getByRole('menu', { name: 'codex-menu actions' })).toBeTruthy();

    fireEvent.pointerDown(document.body);
    expect(screen.queryByRole('menu', { name: 'codex-menu actions' })).toBeNull();
    expect(fetchSpy.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method)).toBe(false);
  });

  it('keeps a pending action listed as unavailable with its reason', async () => {
    let releaseOAuth: (response: Response) => void = () => undefined;
    vi.spyOn(window, 'fetch').mockImplementation((input) => {
      if (String(input) === '/api/v1/oauth-sessions') {
        return new Promise<Response>((resolve) => {
          releaseOAuth = resolve;
        });
      }
      return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
    });
    renderProviderProfilesManager([menuProfile]);

    fireEvent.click(profileAction('OAuth', 'codex-menu'));
    await waitFor(() => {
      const oauth = queryProfileAction('OAuth', 'codex-menu');
      expect(oauth?.getAttribute('aria-disabled')).toBe('true');
      expect(oauth?.textContent).toContain('still running');
    });
    act(() => releaseOAuth({ ok: false, json: async () => ({ detail: 'stopped' }) } as Response));
  });

  it('deletes only after the destructive confirmation is accepted', async () => {
    const fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({ ok: true, json: async () => ({}) } as Response);
    const deleteCalls = () =>
      fetchSpy.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'DELETE');
    renderProviderProfilesManager([menuProfile]);

    fireEvent.click(profileAction('Delete', 'codex-menu'));
    const dialog = screen.getByRole('dialog', { name: 'Delete provider profile' });
    expect(dialog.textContent).toContain('Provider profile "codex-menu" will be deleted.');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Go back' }));
    expect(screen.queryByRole('dialog', { name: 'Delete provider profile' })).toBeNull();
    expect(deleteCalls()).toHaveLength(0);

    fireEvent.click(profileAction('Delete', 'codex-menu'));
    fireEvent.click(
      within(screen.getByRole('dialog', { name: 'Delete provider profile' })).getByRole('button', {
        name: 'Delete profile',
      }),
    );
    await waitFor(() => expect(deleteCalls()).toHaveLength(1));
    expect(String(deleteCalls()[0]![0])).toBe('/api/v1/provider-profiles/codex-menu');
  });
});

describe('bound managed-secret status', () => {
  it.each(['disabled', 'rotated', 'missing'])('shows a %s binding in the profile Status cell', (status) => {
    const queryClient = choicesQueryClient();
    const profile: ProviderProfile = {
      profile_id: 'bound-profile', runtime_id: 'claude_code', provider_id: 'anthropic',
      credential_source: 'secret_ref', runtime_materialization_mode: 'api_key_env',
      secret_refs: { key: 'db://api-key', other: 'env://EXTERNAL' }, max_parallel_runs: 1,
      cooldown_after_429_seconds: 0, rate_limit_policy: 'default', enabled: true,
    };
    renderWithChoices(<ProviderProfilesManager profiles={[profile]} secretSlugs={['api-key']}
      secretStatusBySlug={{ 'api-key': status, EXTERNAL: 'disabled' }} onNotice={vi.fn()} queryClient={queryClient} />);
    const row = screen.getByText('bound-profile').closest('tr')!;
    expect(row.id).toBe('provider-profile-bound-profile');
    const cell = row.querySelector('.provider-profile-status') as HTMLElement;
    expect(within(cell).getByText(`Secret api-key is ${status}. Launches will fail.`)).toBeTruthy();
    expect(cell.textContent).not.toContain('EXTERNAL');
  });
});
