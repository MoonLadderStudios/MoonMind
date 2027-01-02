import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '../../utils/test-utils';
import { renderWithClient } from '../../utils/test-utils';
import { OperationsSettingsSection } from './OperationsSettingsSection';

const workerSnapshot = {
  system: {
    workersPaused: false,
    version: 1,
    updatedAt: '2026-04-26T00:00:00Z',
    reason: 'Normal operation',
  },
  audit: {
    latest: [
      {
        action: 'pause',
        target: 'workers',
        reason: 'Previous maintenance',
        actorUserId: '00000000-0000-0000-0000-000000000001',
        resultStatus: 'succeeded',
        signalStatus: 'succeeded',
        idempotencyKey: 'previous-key',
        createdAt: '2026-04-26T00:01:00Z',
      },
    ],
  },
};

const recentAction = {
  status: 'SUCCEEDED',
  requestedImage: 'ghcr.io/moonladderstudios/moonmind:20260425.1234',
  resolvedDigest: 'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  operator: 'admin@example.com',
  reason: 'Routine release',
  startedAt: '2026-04-25T18:00:00Z',
  completedAt: '2026-04-25T18:04:00Z',
  runDetailUrl: '/workflows/depupd_recent',
  logsArtifactUrl: '/api/artifacts/logs',
  rawCommandLogUrl: null,
  beforeBuildId: 'stable',
  afterBuildId: '20260425.1234',
};

const stackState = {
  stack: 'moonmind',
  projectName: 'moonmind',
  buildId: '20260425.1234',
  currentImage: {
    requestedImage: 'ghcr.io/moonladderstudios/moonmind:stable',
    deployedImage: 'ghcr.io/moonladderstudios/moonmind:stable',
    repository: 'ghcr.io/moonladderstudios/moonmind',
    reference: 'stable',
    resolvedDigest:
      'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    sourceRunId: 'depupd_recent',
    updatedAt: '2026-04-25T18:04:00Z',
    evidence: 'desired_state',
  },
  latestAction: recentAction,
  recentActions: [recentAction],
  controller: { installed: true, reachable: true, message: null },
  policy: {
    repository: 'ghcr.io/moonladderstudios/moonmind',
    defaultReference: 'stable',
    allowedReferences: ['stable', 'latest'],
    recentTags: ['20260425.1234'],
    mutableReferences: ['latest', 'stable'],
    allowedModes: ['changed_services', 'force_recreate'],
  },
};

const stackStateWithHistory = {
  ...stackState,
  recentActions: [
    {
      status: 'FAILED',
      owner: 'workflow',
      requestedImage: 'ghcr.io/moonladderstudios/moonmind:20260425.1234',
      operator: 'admin@example.com',
      reason: 'Routine release failed',
      startedAt: '2026-04-25T18:00:00Z',
      completedAt: '2026-04-25T18:04:00Z',
      runDetailUrl: '/workflows/depupd_recent',
      logsArtifactUrl: '/api/artifacts/logs',
      beforeSummary: 'ghcr.io/moonladderstudios/moonmind:stable',
      afterSummary: 'verification failed',
      rollbackEligibility: {
        eligible: false,
        sourceActionId: 'depupd_recent',
        targetImage: null,
        reason:
          'Rollback through the retired workflow updater is unavailable; update to ghcr.io/moonladderstudios/moonmind:stable instead.',
        evidenceRef: 'art:sha256:before',
      },
    },
  ],
};

const imageTargets = {
  stack: 'moonmind',
  repositories: [
    {
      repository: 'ghcr.io/moonladderstudios/moonmind',
      allowedReferences: ['stable', 'latest'],
      recentTags: ['20260425.1234'],
      digestPinningRecommended: true,
      allowedModes: ['changed_services', 'force_recreate'],
    },
  ],
};

describe('OperationsSettingsSection deployment update card', () => {
  let fetchSpy: MockInstance;
  let confirmSpy: MockInstance;

  beforeEach(() => {
    confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    fetchSpy = vi.spyOn(window, 'fetch').mockImplementation((input) => {
      const url = String(input);
      if (url === '/api/workers') {
        return Promise.resolve({
          ok: true,
          json: async () => workerSnapshot,
        } as Response);
      }
      if (url === '/api/worker-action') {
        return Promise.resolve({
          ok: true,
          json: async () => workerSnapshot,
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/stacks/moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => stackState,
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/image-targets?stack=moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => imageTargets,
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/update') {
        return Promise.resolve({
          ok: true,
          status: 202,
          json: async () => ({
            operationId: 'ui-queued',
            owner: 'controller',
            status: 'QUEUED',
          }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: `Unhandled ${url}`,
        json: async () => ({}),
      } as Response);
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    confirmSpy.mockRestore();
  });

  function renderOperations() {
    renderWithClient(
      <OperationsSettingsSection

        workerPauseConfig={{
          get: '/api/workers',
          post: '/api/worker-action',
          pollIntervalMs: 60_000,
        }}
      />,
    );
  }

  it('lists MoonMind update first, then worker operations and repository scanners', async () => {
    renderOperations();

    const update = await screen.findByRole('region', { name: /moonmind update/i });
    const workers = await screen.findByRole('region', { name: /worker operations/i });
    const scanners = screen.getByText('Repository scanners · Unverified');
    const follows = (earlier: Node, later: Node) =>
      Boolean(earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(follows(update, workers)).toBe(true);
    expect(follows(workers, scanners)).toBe(true);
  });

  it('confirms worker pause and submits operation command metadata', async () => {
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    await within(workerCard).findByRole('button', { name: /pause workers/i });
    const pauseReasonInput = within(workerCard).getAllByLabelText(/^reason$/i)[0];
    if (!pauseReasonInput) {
      throw new Error('Expected worker pause reason input to render.');
    }
    fireEvent.change(pauseReasonInput, {
      target: { value: 'Maintenance window' },
    });
    fireEvent.click(within(workerCard).getByRole('button', { name: /pause workers/i }));

    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Pause workers?'));
      const workerCall = fetchSpy.mock.calls.find(
        ([url]) => String(url) === '/api/worker-action',
      );
      expect(workerCall).toBeDefined();
      expect(JSON.parse(String(workerCall?.[1]?.body))).toEqual({
        action: 'pause',
        reason: 'Maintenance window',
        confirmation: expect.stringContaining('Pause workers confirmed'),
        idempotencyKey: expect.stringMatching(/^worker-pause-/),
      });
    });
    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('reach a safe point'));
  });

  it('resumes workers without a drain check', async () => {
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    await within(workerCard).findByRole('button', { name: /resume workers/i });
    fireEvent.change(within(workerCard).getAllByLabelText(/^reason$/i)[1]!, {
      target: { value: 'Maintenance complete' },
    });
    fireEvent.click(within(workerCard).getByRole('button', { name: /resume workers/i }));

    await waitFor(() => {
      const workerCall = fetchSpy.mock.calls.find(
        ([url]) => String(url) === '/api/worker-action',
      );
      expect(workerCall).toBeDefined();
      expect(JSON.parse(String(workerCall?.[1]?.body))).toEqual({
        action: 'resume',
        reason: 'Maintenance complete',
        idempotencyKey: expect.stringMatching(/^worker-resume-/),
      });
    });
    expect(confirmSpy).not.toHaveBeenCalled();
  });

  it('renders audit result details for recent pause actions', async () => {
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    expect(await within(workerCard).findByText('PAUSE')).toBeTruthy();
    expect(within(workerCard).getByText(/target: workers/i)).toBeTruthy();
    expect(within(workerCard).getByText(/result: succeeded/i)).toBeTruthy();
    expect(within(workerCard).getByText(/actor: 00000000-0000-0000-0000-000000000001/i)).toBeTruthy();
    expect(within(workerCard).getByText(/idempotency: previous-key/i)).toBeTruthy();
  });

  it('does not show or fetch retired shard health', async () => {
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    await within(workerCard).findByRole('button', { name: 'Pause workers' });
    expect(within(workerCard).queryByRole('heading', { name: /per-worker health/i })).toBeNull();
    expect(within(workerCard).queryByText(/no worker shards registered/i)).toBeNull();
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === '/api/v1/operations/codex/shards'),
    ).toBe(false);
  });

  it('renders deployment state inside Operations without top-level deployment navigation', async () => {
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByText('ghcr.io/moonladderstudios/moonmind:stable');
    expect(within(card).getByText('v20260425.1234')).toBeTruthy();
    expect(within(card).getByText('ghcr.io/moonladderstudios/moonmind:stable')).toBeTruthy();
    expect(within(card).getAllByText('moonmind').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByRole('navigation', { name: /deployment/i })).toBeNull();
  });

  it('defaults the target reference to latest, warns for mutable tags, and omits runner image controls', async () => {
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    const reference = (await within(card).findByLabelText(/update to/i)) as HTMLInputElement;
    expect(reference.value).toBe('latest');
    expect(within(card).getByText(/latest is mutable/i)).toBeTruthy();

    const mode = within(card).getByLabelText(/update mode/i) as HTMLSelectElement;
    expect(mode.value).toBe('changed_services');
    expect(within(mode).getByRole('option', { name: /force recreate all services/i })).toBeTruthy();
    expect(within(card).queryByLabelText(/updater runner/i)).toBeNull();
  });

  it('omits the update mode selector when only changed services is allowed', async () => {
    fetchSpy.mockImplementation((input) => {
      const url = String(input);
      if (url === '/api/workers') {
        return Promise.resolve({
          ok: true,
          json: async () => workerSnapshot,
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/stacks/moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            ...stackState,
            policy: { ...stackState.policy, allowedModes: ['changed_services'] },
          }),
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/image-targets?stack=moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            ...imageTargets,
            repositories: imageTargets.repositories.map(({ allowedModes, ...repository }) => repository),
          }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: `Unhandled ${url}`,
        json: async () => ({}),
      } as Response);
    });

    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByText('v20260425.1234');
    expect(within(card).queryByLabelText(/update mode/i)).toBeNull();
  });

  it('submits the typed deployment payload without requiring a reason', async () => {
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });

    fireEvent.change(await within(card).findByLabelText(/update to/i), {
      target: { value: 'v20260507.2470' },
    });
    fireEvent.click(
      await within(card).findByRole('button', { name: /update moonmind/i }),
    );

    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Current image: ghcr.io/moonladderstudios/moonmind:stable'));
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Target image: ghcr.io/moonladderstudios/moonmind:v20260507.2470'));
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Mode: Restart changed services'));
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Services may restart'));
    });

    await waitFor(() => {
      const updateCall = fetchSpy.mock.calls.find(([url]) => String(url) === '/api/v1/operations/deployment/update');
      expect(updateCall).toBeDefined();
      expect(JSON.parse(String(updateCall?.[1]?.body))).toMatchObject({
        stack: 'moonmind',
        image: {
          repository: 'ghcr.io/moonladderstudios/moonmind',
          reference: 'v20260507.2470',
        },
        mode: 'changed_services',
        removeOrphans: true,
        wait: true,
        runSmokeCheck: false,
        pauseWork: false,
        pruneOldImages: false,
        requestId: expect.stringMatching(/^[A-Za-z0-9][A-Za-z0-9._-]*$/),
      });
      expect(JSON.parse(String(updateCall?.[1]?.body))).not.toHaveProperty('reason');
    });
    expect(
      await within(card).findByText(/update accepted by the controller: operation ui-queued \(queued\)/i),
    ).toBeTruthy();
  });

  it('renders update history and hides raw command-log links by default', async () => {
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByRole('heading', { name: /update history/i });
    expect(within(card).getAllByText('SUCCEEDED').length).toBeGreaterThan(0);
    expect(within(card).getByText(/admin@example.com/i)).toBeTruthy();
    expect(within(card).getByRole('link', { name: /run detail/i }).getAttribute('href')).toBe(
      '/workflows/depupd_recent',
    );
    expect(within(card).getByRole('link', { name: /^logs$/i }).getAttribute('href')).toBe(
      '/api/artifacts/logs',
    );
    expect(within(card).queryByRole('link', { name: /raw command/i })).toBeNull();
  });

  function mockStackState(state: unknown) {
    fetchSpy.mockImplementation((input) => {
      const url = String(input);
      if (url === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => workerSnapshot } as Response);
      }
      if (url === '/api/v1/operations/deployment/stacks/moonmind') {
        return Promise.resolve({ ok: true, json: async () => state } as Response);
      }
      if (url === '/api/v1/operations/deployment/image-targets?stack=moonmind') {
        return Promise.resolve({ ok: true, json: async () => imageTargets } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) } as Response);
    });
  }

  it('shows recent updates first and keeps older history and the legacy disclaimer behind one disclosure', async () => {
    const NIL_UUID = '00000000-0000-0000-0000-000000000000';
    const legacyReason =
      'Rollback through the retired workflow updater is unavailable; update to an earlier image instead.';
    const legacy = Array.from({ length: 6 }, (_, index) => ({
      status: 'SUCCEEDED',
      owner: 'workflow',
      requestedImage: `ghcr.io/moonladderstudios/moonmind:legacy-${index}`,
      operator: NIL_UUID,
      startedAt: `2026-04-0${index + 1}T10:00:00Z`,
      completedAt: `2026-04-0${index + 1}T10:05:00Z`,
      runDetailUrl: `/workflows/legacy-${index}`,
      rollbackEligibility: { eligible: false, sourceActionId: `legacy-${index}`, targetImage: null, reason: legacyReason },
    }));
    const running = {
      status: 'RUNNING',
      requestedImage: 'ghcr.io/moonladderstudios/moonmind:latest',
      startedAt: '2026-04-26T09:00:00Z',
      runDetailUrl: '/workflows/running-update',
    };
    mockStackState({ ...stackState, recentActions: [running, recentAction, ...legacy] });

    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByRole('heading', { name: /update history/i });
    // The ongoing update stays visible in the default view.
    const runningLink = within(card).getAllByRole('link', { name: /run detail/i })
      .find((link) => link.getAttribute('href') === '/workflows/running-update');
    expect(runningLink?.closest('details')).toBeNull();

    const older = card.querySelector<HTMLDetailsElement>('details.deployment-history-older');
    expect(older).not.toBeNull();
    expect(older?.open).toBe(false);
    expect(older?.querySelector('summary')?.textContent).toBe('Show 5 older updates');
    // The repeated legacy disclaimer and the nil operator UUID are not repeated per row.
    expect(within(card).getAllByText(legacyReason)).toHaveLength(1);
    expect(within(card).queryByText(new RegExp(NIL_UUID))).toBeNull();
  });

  it('keeps differing legacy rollback guidance attached to its own update', async () => {
    const reasonFor = (image: string) =>
      `Rollback through the retired workflow updater is unavailable; update to ${image} instead.`;
    const legacy = ['prior-a', 'prior-b'].map((tag, index) => ({
      status: 'SUCCEEDED',
      owner: 'workflow',
      requestedImage: `ghcr.io/moonladderstudios/moonmind:legacy-${index}`,
      startedAt: `2026-04-0${index + 1}T10:00:00Z`,
      completedAt: `2026-04-0${index + 1}T10:05:00Z`,
      runDetailUrl: `/workflows/legacy-${index}`,
      rollbackEligibility: {
        eligible: false,
        sourceActionId: `legacy-${index}`,
        targetImage: null,
        reason: reasonFor(`ghcr.io/moonladderstudios/moonmind:${tag}`),
      },
    }));
    mockStackState({ ...stackState, recentActions: legacy });

    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByRole('heading', { name: /update history/i });
    legacy.forEach((action) => {
      const reason = within(card).getByText(action.rollbackEligibility.reason);
      const row = within(card).getAllByRole('link', { name: /run detail/i })
        .find((link) => link.getAttribute('href') === action.runDetailUrl)
        ?.closest('.rounded-2xl');
      expect(row?.contains(reason)).toBe(true);
    });
  });

  it('renders update timestamps as readable dates with the ISO value kept for inspection', async () => {
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByRole('heading', { name: /update history/i });
    const stamp = card.querySelector<HTMLTimeElement>('time[datetime="2026-04-25T18:04:00Z"]');
    expect(stamp).not.toBeNull();
    expect(stamp?.getAttribute('title')).toBe('2026-04-25T18:04:00Z');
    expect(stamp?.textContent).not.toContain('2026-04-25T18:04:00Z');
    expect(within(card).queryByText(/2026-04-25T18:04:00Z/)).toBeNull();
  });

  it('offers pause and resume only: no drain mode, drain metrics, fleet health or command catalog', async () => {
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    expect(await within(workerCard).findByRole('button', { name: 'Pause workers' })).toBeTruthy();
    expect(within(workerCard).getByRole('button', { name: 'Resume workers' })).toBeTruthy();
    expect(within(workerCard).getByRole('heading', { name: 'Work admission open' })).toBeTruthy();
    expect(within(workerCard).getByRole('heading', { name: 'Recent actions' })).toBeTruthy();

    expect(within(workerCard).queryByLabelText('Mode')).toBeNull();
    expect(within(workerCard).queryByText(/drain|quiesce/i)).toBeNull();
    for (const retired of ['Queued', 'Running', 'Stale', 'Drained']) {
      expect(within(workerCard).queryByText(retired)).toBeNull();
    }
    expect(within(workerCard).queryByRole('heading', { name: /worker fleet health/i })).toBeNull();
    expect(within(workerCard).queryByRole('heading', { name: /command catalog/i })).toBeNull();
  });

  it('keeps a pause recorded without workflow confirmations paused and resumable', async () => {
    // A deployment paused by the retired drain mode has no control batch.
    const original = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true, reason: 'Host maintenance' },
          signalStatus: 'succeeded',
          control: null,
        }) } as Response);
      }
      return original(input, init);
    });
    renderOperations();

    const workerCard = await screen.findByRole('region', { name: /worker operations/i });
    expect(await within(workerCard).findByRole('heading', { name: 'New work admission paused' })).toBeTruthy();
    expect(within(workerCard).getByText('Host maintenance')).toBeTruthy();
    expect(within(workerCard).getByRole('button', { name: 'Resume workers' })).toBeTruthy();
  });

  it('keeps workflow-backed history readable with rollback unavailable', async () => {
    fetchSpy.mockImplementation((input) => {
      const url = String(input);
      if (url === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => workerSnapshot } as Response);
      }
      if (url === '/api/v1/operations/deployment/stacks/moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => stackStateWithHistory,
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/image-targets?stack=moonmind') {
        return Promise.resolve({ ok: true, json: async () => imageTargets } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) } as Response);
    });

    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    expect(
      await within(card).findByText(/rollback through the retired workflow updater is unavailable/i),
    ).toBeTruthy();
    expect(within(card).getByRole('link', { name: /run detail/i }).getAttribute('href')).toBe(
      '/workflows/depupd_recent',
    );
    expect(within(card).queryByRole('button', { name: /roll back/i })).toBeNull();
  });

  const failedControllerAction = {
    id: 'ctl-ui-1',
    kind: 'update',
    status: 'FAILED',
    owner: 'controller',
    operationId: 'ui-1',
    requestedImage: 'ghcr.io/moonladderstudios/moonmind:20260507.2470',
    installedImage: null,
    resolvedDigest: null,
    startedAt: '2026-05-07T18:00:00Z',
    completedAt: '2026-05-07T18:03:00Z',
    runDetailUrl: null,
    logsArtifactUrl: null,
    errorSummary: 'attempt 1: pull failed: manifest unknown (latest attempt 3: pull failed)',
    attempts: [
      { attempt: 1, error: 'pull failed: manifest unknown', at: '2026-05-07T18:01:00Z' },
      { attempt: 3, error: 'pull failed', at: '2026-05-07T18:03:00Z' },
    ],
    attemptGroup: 1,
    verification: [
      { name: 'operator-access:http://localhost:7000', status: 'failed', detail: 'health check failed' },
    ],
    retryAllowed: true,
    rollbackEligibility: null,
  };

  function mockControllerState(
    controller: { installed: boolean; reachable: boolean; message?: string | null },
    extra: (url: string, init?: RequestInit) => Promise<Response> | null = () => null,
    recentActions: unknown[] = [failedControllerAction, recentAction],
  ) {
    fetchSpy.mockImplementation((input, init) => {
      const url = String(input);
      const handled = extra(url, init);
      if (handled) {
        return handled;
      }
      if (url === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => workerSnapshot } as Response);
      }
      if (url === '/api/v1/operations/deployment/stacks/moonmind') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            ...stackState,
            controller,
            latestAction: failedControllerAction,
            recentActions,
          }),
        } as Response);
      }
      if (url === '/api/v1/operations/deployment/image-targets?stack=moonmind') {
        return Promise.resolve({ ok: true, json: async () => imageTargets } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, json: async () => ({}) } as Response);
    });
  }

  it('shows the controller operation target, installed state, original error, and logs', async () => {
    mockControllerState({ installed: true, reachable: true, message: null });
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    expect(await within(card).findByText('Operation ui-1')).toBeTruthy();
    expect(within(card).getByText(/updates run in the standalone deployment controller/i)).toBeTruthy();
    expect(within(card).getByText('not confirmed')).toBeTruthy();
    expect(
      within(card).getByText(/Error: attempt 1: pull failed: manifest unknown/),
    ).toBeTruthy();
    expect(within(card).getByText(/Verification failed: operator-access/)).toBeTruthy();
    expect(within(card).getByText('Controller logs')).toBeTruthy();
    expect(within(card).getByText(/Attempt 1 · 2026-05-07T18:01:00Z: pull failed: manifest unknown/)).toBeTruthy();
    // Historical workflow-backed updates remain readable beside it.
    expect(within(card).getByRole('link', { name: /run detail/i }).getAttribute('href')).toBe(
      '/workflows/depupd_recent',
    );
  });

  it('requests the controller retry for a failed operation', async () => {
    mockControllerState({ installed: true, reachable: true }, (url, init) =>
      url === '/api/v1/operations/deployment/operations/ui-1/retry' && init?.method === 'POST'
        ? Promise.resolve({
            ok: true,
            status: 202,
            json: async () => ({
              operationId: 'ui-1',
              owner: 'controller',
              status: 'RUNNING',
            }),
          } as Response)
        : null,
    );
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    fireEvent.click(await within(card).findByRole('button', { name: /retry operation/i }));

    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('Retry deployment operation?'));
      expect(
        fetchSpy.mock.calls.some(
          ([url, init]) =>
            String(url) === '/api/v1/operations/deployment/operations/ui-1/retry' &&
            init?.method === 'POST',
        ),
      ).toBe(true);
    });
    expect(
      await within(card).findByText(/retry accepted by the controller: operation ui-1/i),
    ).toBeTruthy();
  });

  it.each([false, true])('recovers from controller startup without submitting (installed=%s)', async (installed) => {
    const controller = {
      installed,
      reachable: false,
      message: 'Controller unavailable. Run ./tools/update-moonmind.sh on the host.',
    };
    mockControllerState(controller);
    vi.useFakeTimers();
    try {
      renderOperations();
      await act(() => vi.advanceTimersByTimeAsync(100));
      const card = screen.getByRole('region', { name: /moonmind update/i });
      const submit = within(card).getByRole('button', { name: /update moonmind/i }) as HTMLButtonElement;
      expect(submit.disabled).toBe(true);
      expect(within(card).getByRole('alert').textContent?.match(/update-moonmind\.sh/g)).toHaveLength(1);
      controller.installed = true;
      controller.reachable = true;
      await act(() => vi.advanceTimersByTimeAsync(6_000));
      expect(within(card).queryByRole('alert')).toBeNull();
      expect(submit.disabled).toBe(false);
      const stackReads = () => fetchSpy.mock.calls.filter(([url]) => String(url).endsWith('/stacks/moonmind')).length;
      expect(stackReads()).toBeGreaterThan(1);
      const reads = stackReads();
      await act(() => vi.advanceTimersByTimeAsync(15_000));
      expect(stackReads()).toBe(reads);
      expect(fetchSpy.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('reports an unreachable controller and does not offer dashboard submission', async () => {
    mockControllerState(
      {
        installed: true,
        reachable: false,
        message: 'The deployment controller is unavailable: controller endpoint is unreachable.',
      },
      () => null,
      [failedControllerAction, stackStateWithHistory.recentActions[0]],
    );
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    const alert = await within(card).findByRole('alert');
    expect(alert.textContent).toContain('controller endpoint is unreachable');
    expect(alert.textContent).toContain('./tools/update-moonmind.sh');
    const submit = within(card).getByRole('button', { name: /update moonmind/i }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    const retry = within(card).getByRole('button', { name: /retry operation/i }) as HTMLButtonElement;
    expect(retry.disabled).toBe(true);
    expect(within(card).queryByRole('button', { name: /roll back/i })).toBeNull();
  });

  it('names the host repair route and does not submit when no controller is installed', async () => {
    mockControllerState(
      {
        installed: false,
        reachable: false,
        message:
          'The standalone deployment controller is not installed. Run the host update command (./tools/update-moonmind.sh) to install it and update through it.',
      },
      () => null,
      [recentAction],
    );
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    const alert = await within(card).findByRole('alert');
    expect(alert.textContent).toContain('not installed');
    expect(alert.textContent).toContain('./tools/update-moonmind.sh');
    expect(alert.textContent).not.toMatch(/workflow/i);
    const submit = within(card).getByRole('button', { name: /update moonmind/i }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
  });

  it('reuses one request identity until the update is answered', async () => {
    const bodies: Array<{ requestId?: string; image?: { reference?: string } }> = [];
    let answer: 'network' | 'unavailable' | 'accepted' = 'network';
    mockControllerState({ installed: true, reachable: true }, (url, init) => {
      if (url !== '/api/v1/operations/deployment/update') {
        return null;
      }
      bodies.push(JSON.parse(String(init?.body)));
      if (answer === 'network') {
        return Promise.reject(new TypeError('Failed to fetch'));
      }
      if (answer === 'unavailable') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              detail: {
                code: 'deployment_controller_unavailable',
                message: 'The deployment controller is unavailable: controller did not answer.',
              },
            }),
            { status: 503, headers: { 'Content-Type': 'application/json' } },
          ),
        );
      }
      return Promise.resolve({
        ok: true,
        status: 202,
        json: async () => ({ operationId: `ui-${bodies.at(-1)?.requestId}`, owner: 'controller', status: 'RUNNING' }),
      } as Response);
    });
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    const submit = await within(card).findByRole('button', { name: /update moonmind/i });
    fireEvent.click(submit);
    await waitFor(() => expect(bodies).toHaveLength(1));
    await within(card).findByText(/failed to fetch/i);

    answer = 'unavailable';
    fireEvent.click(submit);
    await waitFor(() => expect(bodies).toHaveLength(2));
    await within(card).findByText(/controller did not answer/i);

    answer = 'accepted';
    fireEvent.click(submit);
    await waitFor(() => expect(bodies).toHaveLength(3));
    await within(card).findByText(/update accepted by the controller/i);
    // An unanswered or unconfirmed submission is retried as the same intent.
    expect(new Set(bodies.map((body) => body.requestId)).size).toBe(1);

    // Once answered, the next submission is a new intent.
    fireEvent.click(submit);
    await waitFor(() => expect(bodies).toHaveLength(4));
    expect(bodies[3]?.requestId).not.toBe(bodies[0]?.requestId);
  });

  it('starts a new request identity after the controller refuses an update', async () => {
    const bodies: Array<{ requestId?: string }> = [];
    mockControllerState({ installed: true, reachable: true }, (url, init) => {
      if (url !== '/api/v1/operations/deployment/update') {
        return null;
      }
      bodies.push(JSON.parse(String(init?.body)));
      return Promise.resolve(
        new Response(
          JSON.stringify({ detail: { code: 'invalid_target', message: 'Target image is not allowed.' } }),
          { status: 422, headers: { 'Content-Type': 'application/json' } },
        ),
      );
    });
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    const submit = await within(card).findByRole('button', { name: /update moonmind/i });
    fireEvent.click(submit);
    await within(card).findByText('Target image is not allowed.');

    fireEvent.click(submit);
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(bodies[1]?.requestId).not.toBe(bodies[0]?.requestId);
  });

  it('shows an unreadable controller status as unknown, never queued', async () => {
    mockControllerState({ installed: true, reachable: true }, () => null, [
      { ...failedControllerAction, status: 'UNKNOWN', retryAllowed: false, completedAt: null },
    ]);
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    await within(card).findByText('Operation ui-1');
    expect(within(card).getAllByText('UNKNOWN').length).toBeGreaterThan(0);
    expect(within(card).queryByText('QUEUED')).toBeNull();
  });

  it('names the controller operation that accepted a submitted update', async () => {
    mockControllerState({ installed: true, reachable: true }, (url) =>
      url === '/api/v1/operations/deployment/update'
        ? Promise.resolve({
            ok: true,
            status: 202,
            json: async () => ({
              operationId: 'ui-2',
              owner: 'controller',
              status: 'RUNNING',
            }),
          } as Response)
        : null,
    );
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    fireEvent.click(await within(card).findByRole('button', { name: /update moonmind/i }));
    expect(
      await within(card).findByText(/update accepted by the controller: operation ui-2 \(running\)/i),
    ).toBeTruthy();
  });

  it('reports a busy controller with the operation that owns the stack', async () => {
    mockControllerState({ installed: true, reachable: true }, (url) =>
      url === '/api/v1/operations/deployment/update'
        ? Promise.resolve(
            new Response(
              JSON.stringify({
                detail: {
                  code: 'deployment_controller_busy',
                  message: 'Another deployment operation owns this stack.',
                  activeOperationId: 'host-9',
                },
              }),
              { status: 409, headers: { 'Content-Type': 'application/json' } },
            ),
          )
        : null,
    );
    renderOperations();

    const card = await screen.findByRole('region', { name: /moonmind update/i });
    fireEvent.click(await within(card).findByRole('button', { name: /update moonmind/i }));
    expect(
      await within(card).findByText(/owns this stack\. \(active operation host-9\)/i),
    ).toBeTruthy();
  });
  it.each([
    ['accepted', 'pending', 'Pause requested; confirmation pending'],
    ['unknown', 'unknown', 'Pause partially confirmed'],
    ['failed', 'failed', 'Pause failed'],
    ['safe_point', 'succeeded', 'Workers paused'],
  ])('renders %s control evidence without promoting acceptance', async (state, signalStatus, label) => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus,
          control: { enumerated: true, targets: [{ workflowId: 'visible-target', runId: 'visible-run', state }] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    expect(await screen.findByRole('heading', { name: label })).toBeTruthy();
    expect(await screen.findByText(/Control confirmations \(/)).toBeTruthy();
    if (state !== 'safe_point') expect(screen.queryByRole('heading', { name: 'Workers paused' })).toBeNull();
  });

  it('explains an empty enumeration instead of claiming a confirmed pause', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'empty',
          control: { enumerated: true, targets: [] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    expect(await screen.findByRole('heading', { name: 'No eligible runs found; admission pause still applies' })).toBeTruthy();
    expect(await screen.findByText(/not prove every worker process/i)).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'Workers paused' })).toBeNull();
  });

  it('surfaces blocked enumeration with confirmation pending', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'unknown',
          control: { enumerated: false, enumerationError: 'control_visibility_unavailable', targets: [] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    expect(await screen.findByRole('heading', { name: 'Target enumeration blocked; confirmation pending' })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'Workers paused' })).toBeNull();
  });

  it('treats already-terminal targets as a confirmed pause', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'succeeded',
          control: { enumerated: true, targets: [
            { workflowId: 'paused-target', runId: 'run-1', state: 'safe_point' },
            { workflowId: 'vanished-target', runId: 'run-2', state: 'already_terminal' },
          ] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    expect(await screen.findByRole('heading', { name: 'Workers paused' })).toBeTruthy();
  });

  it('does not claim a confirmed pause when enumeration is truncated', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/workers') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'partial',
          control: { enumerated: false, enumerationError: 'control_enumeration_truncated', targets: [
            { workflowId: 'confirmed-target', runId: 'run-1', state: 'safe_point' },
          ] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    expect(await screen.findByRole('heading', { name: 'Target enumeration blocked; confirmation pending' })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'Workers paused' })).toBeNull();
  });

  it('acknowledges an accepted pause without a success toast', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/worker-action') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'pending',
          control: { enumerated: true, targets: [{ workflowId: 'visible-target', runId: 'visible-run', state: 'accepted' }] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    const card = await screen.findByRole('region', { name: /worker operations/i });
    await within(card).findByRole('button', { name: /pause workers/i });
    fireEvent.change(within(card).getAllByLabelText(/^reason$/i)[0]!, { target: { value: 'Maintenance' } });
    fireEvent.click(within(card).getByRole('button', { name: /pause workers/i }));
    expect(await within(card).findByText('Pause request recorded. Check the workflow confirmations below.')).toBeTruthy();
    expect(within(card).queryByText(/paused successfully/i)).toBeNull();
  });

  it('says so when a pause finds no running workflows to confirm', async () => {
    const originalFetch = fetchSpy.getMockImplementation()!;
    fetchSpy.mockImplementation((input, init) => {
      if (String(input) === '/api/worker-action') {
        return Promise.resolve({ ok: true, json: async () => ({
          ...workerSnapshot,
          system: { ...workerSnapshot.system, workersPaused: true },
          signalStatus: 'empty',
          control: { enumerated: true, targets: [] },
        }) } as Response);
      }
      return originalFetch(input, init);
    });
    renderOperations();
    const card = await screen.findByRole('region', { name: /worker operations/i });
    await within(card).findByRole('button', { name: /pause workers/i });
    fireEvent.change(within(card).getAllByLabelText(/^reason$/i)[0]!, { target: { value: 'Maintenance' } });
    fireEvent.click(within(card).getByRole('button', { name: /pause workers/i }));
    expect(await within(card).findByText('New work admission paused. No running workflows were found to pause.')).toBeTruthy();
    expect(within(card).queryByText(/check the workflow confirmations/i)).toBeNull();
  });

});
