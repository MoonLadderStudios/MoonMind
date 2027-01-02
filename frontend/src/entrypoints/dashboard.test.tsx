import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
  type MockInstance,
} from 'vitest';

import type { BootPayload } from '../boot/parseBootPayload';
import { DashboardSystemMenu } from '../components/DashboardSystemMenu';
import { act, fireEvent, renderWithClient, screen, waitFor, within } from '../utils/test-utils';
import { DashboardApp } from './dashboard-app';
import { navigateTo } from '../lib/navigation';
import { MemoryRouter, useLocation } from 'react-router-dom';
import {
  readDashboardPreferences,
  resetDashboardPreferences,
  updateDashboardPreferences,
} from '../utils/dashboardPreferences';
import { DASHBOARD_DESTINATIONS } from '../lib/dashboardRoutes';
import { SKILLS_CREATE_REQUEST_EVENT } from '../lib/skillsCreateRequest';

const animatedNavIconMocks = vi.hoisted(() => ({
  moonStart: vi.fn(),
  moonStop: vi.fn(),
  rocketStart: vi.fn(),
  rocketStop: vi.fn(),
  settingsStart: vi.fn(),
  settingsStop: vi.fn(),
  sparklesStart: vi.fn(),
  sparklesStop: vi.fn(),
}));

vi.mock('@xterm/xterm', () => {
  class MockTerminal {
    cols = 80;
    rows = 24;
    private element: HTMLElement | null = null;
    constructor(_options?: unknown) {}
    loadAddon(_addon: unknown) {}
    open(element: HTMLElement) {
      this.element = element;
      element.setAttribute('data-testid', 'oauth-xterm');
    }
    write(data: string) {
      if (this.element) {
        this.element.textContent = `${this.element.textContent ?? ''}${data}`;
      }
    }
    writeln(data: string) {
      this.write(`${data}\n`);
    }
    onData(_callback: (data: string) => void) {
      return { dispose: vi.fn() };
    }
    getSelection() {
      return this.element?.textContent ?? '';
    }
    dispose() {}
  }

  return { Terminal: MockTerminal };
});

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class MockFitAddon {
    fit() {}
  },
}));

vi.mock('lucide-animated', async () => {
  const React = await vi.importActual<typeof import('react')>('react');
  type AnimatedIconProps = {
    'aria-hidden'?: boolean | 'true' | 'false';
    animateOnHover?: boolean;
    className?: string;
    size?: number;
  };

  function createAnimatedIcon(
    testId: string,
    startAnimation: () => void,
    stopAnimation: () => void,
  ) {
    return React.forwardRef<unknown, AnimatedIconProps>((props, ref) => {
      React.useImperativeHandle(ref, () => ({
        startAnimation,
        stopAnimation,
      }));
      return React.createElement('svg', {
        'aria-hidden': props['aria-hidden'],
        className: props.className,
        'data-animate-on-hover': String(props.animateOnHover),
        'data-size': props.size,
        'data-testid': testId,
      });
    });
  }

  return {
    MoonIcon: createAnimatedIcon(
      'animated-nav-icon-schedules',
      animatedNavIconMocks.moonStart,
      animatedNavIconMocks.moonStop,
    ),
    RocketIcon: createAnimatedIcon(
      'animated-nav-icon-create',
      animatedNavIconMocks.rocketStart,
      animatedNavIconMocks.rocketStop,
    ),
    SettingsIcon: createAnimatedIcon(
      'animated-nav-icon-settings',
      animatedNavIconMocks.settingsStart,
      animatedNavIconMocks.settingsStop,
    ),
    SparklesIcon: createAnimatedIcon(
      'animated-nav-icon-skills',
      animatedNavIconMocks.sparklesStart,
      animatedNavIconMocks.sparklesStop,
    ),
  };
});

// Rows the mocked Workflows and Skills tables report as visible (after their
// filters and sort); null means the table has not settled.
const visibleItemsMock = vi.hoisted(() => ({
  workflows: null as string[] | null,
  skills: null as string[] | null,
}));

vi.mock('./skills', async () => {
  const { usePublishVisibleCollectionItems } = await vi.importActual<
    typeof import('../lib/visibleCollectionItems')
  >('../lib/visibleCollectionItems');
  return { default: function MockSkillsPage({ payload }: { payload: BootPayload }) {
    const initialData = payload.initialData as {
      dashboardConfig?: { initialPath?: string };
      skillsListDisplayMode?: unknown;
      skillsListDisplayStatus?: unknown;
    } | undefined;
    usePublishVisibleCollectionItems(
      'skill',
      window.location.pathname === '/skills' ? visibleItemsMock.skills : null,
    );
    return (
      <div>
        <div>Skills page loaded</div>
        <div>Skills route path: {initialData?.dashboardConfig?.initialPath ?? 'unknown'}</div>
        <div>Skills list display: {String(initialData?.skillsListDisplayMode ?? 'unset')}</div>
      </div>
    );
  } };
});

vi.mock('./workflow-list', () => ({
  default: () => <div>Workflow list route loaded</div>,
}));

vi.mock('./workflows-workspace', async () => {
  const { usePublishVisibleCollectionItems } = await vi.importActual<
    typeof import('../lib/visibleCollectionItems')
  >('../lib/visibleCollectionItems');
  return { default: function MockWorkflowsWorkspace({ payload }: { payload: BootPayload }) {
    const isDetailRoute =
      window.location.pathname.startsWith('/workflows/') && window.location.pathname !== '/workflows/new';
    const isCreateRoute = window.location.pathname === '/workflows/new';
    usePublishVisibleCollectionItems(
      'workflow',
      window.location.pathname === '/workflows' ? visibleItemsMock.workflows : null,
    );
    if (
      window.location.pathname === '/workflows/crash-route'
      || new URLSearchParams(window.location.search).get('rerunExecutionId') === 'crash-mode'
    ) {
      throw new Error('workflow page render failed');
    }
    const initialData = payload.initialData as {
      dashboardConfig?: Record<string, unknown>;
      workflowListDisplayStatus?: unknown;
    } | undefined;
    const repository = initialData?.dashboardConfig?.defaultRepository;
    return (
      <div data-testid="workflows-workspace-route">
        <div>Workflow page status: {String(initialData?.workflowListDisplayStatus ?? 'unset')}</div>
        <a href="/workflows/mm%3A97d44980-355c-4300-96a7-0ad166440d95?source=temporal">
          Mock workflow title
        </a>
        {isDetailRoute ? (
          <div>Workflow detail route loaded: {window.location.pathname}</div>
        ) : isCreateRoute ? (
          <>
            <div>Workflow start route loaded</div>
            <div>Workflow start default repository: {typeof repository === 'string' ? repository : 'none'}</div>
          </>
        ) : (
          <div>Workflow list route loaded</div>
        )}
      </div>
    );
  } };
});

const workflowDetailMock = vi.hoisted(() => ({
  initialPathByNode: new WeakMap<HTMLElement, string>(),
}));

vi.mock('./workflow-detail', () => {
  return {
    default: () => (
      <div
        ref={(node) => {
          if (!node) {
            return;
          }
          if (!workflowDetailMock.initialPathByNode.has(node)) {
            workflowDetailMock.initialPathByNode.set(node, window.location.pathname);
          }
          node.textContent = `Workflow detail initial path: ${workflowDetailMock.initialPathByNode.get(node)}`;
        }}
      />
    ),
  };
});

vi.mock('./workflow-start', () => ({
  default: ({ payload }: { payload: BootPayload }) => {
    const initialData = payload.initialData as {
      dashboardConfig?: Record<string, unknown>;
      workflowListDisplayMode?: unknown;
    } | undefined;
    const repository = initialData?.dashboardConfig?.defaultRepository;
    return (
      <>
        <div>Workflow start route loaded</div>
        <div>Workflow start default repository: {typeof repository === 'string' ? repository : 'none'}</div>
        <div>Workflow start list display: {String(initialData?.workflowListDisplayMode ?? 'unset')}</div>
      </>
    );
  },
}));

vi.mock('./settings', () => {
  const MockSettingsPage = ({ payload }: { payload: BootPayload }) => {
    const initialData = payload.initialData as { workerPause?: { get?: string } } | undefined;
    return <div>Worker snapshot: {initialData?.workerPause?.get}</div>;
  };
  return {
    SettingsEntryPage: MockSettingsPage,
    OperationsSettingsPage: MockSettingsPage,
    ProvidersSecretsSettingsPage: MockSettingsPage,
  };
});

function uiInfo(overrides: Record<string, unknown> = {}) {
  return {
    app: 'moonmind',
    buildId: 'test-build',
    apiBase: '/api',
    features: {
      workflowList: true,
      workflowActions: true,
      workflowLiveUpdates: true,
      artifacts: true,
      schedules: true,
      skills: true,
      settingsProvidersSecrets: true,
      settingsInstance: true,
      settingsOperations: true,
      remediationCollection: false,
      omnigentAgents: false,
      omnigentPolicies: false,
    },
    limits: {},
    endpoints: {
      workflows: '/api/executions',
      workflowUpdatesPoll: '/api/executions',
    },
    dashboardConfig: {
      initialPath: '/workflows/new',
      pollIntervalsMs: { list: 60_000, detail: 60_000, events: 60_000 },
    },
    workerPause: {
      get: '/api/system/worker-pause',
      post: '/api/system/worker-pause',
    },
    ...overrides,
  };
}

describe('Dashboard shared entry', () => {
  let fetchSpy: MockInstance;
  const originalWebSocket = window.WebSocket;
  const originalMatchMedia = window.matchMedia;

  beforeEach(() => {
    Object.values(animatedNavIconMocks).forEach((mock) => mock.mockClear());
    fetchSpy = vi.spyOn(window, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({
          ok: true,
          json: async () => uiInfo(),
        } as Response);
      }
      if (url === '/api/v1/secrets') {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [] }),
        } as Response);
      }
      if (url === '/api/v1/provider-profiles') {
        return Promise.resolve({
          ok: true,
          json: async () => [],
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: async () => 'Unhandled fetch',
      } as Response);
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    visibleItemsMock.workflows = null;
    visibleItemsMock.skills = null;
    window.WebSocket = originalWebSocket;
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: originalMatchMedia,
    });
    document.querySelectorAll('[data-nav]').forEach((node) => node.remove());
    window.localStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  it('MM-1107 animates lucide nav icons from the whole route link hover', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const workflowsLink = screen.getByRole('link', { name: 'Workflows' });
    expect(workflowsLink.querySelector('[data-testid^="animated-nav-icon-"]')).toBeNull();

    const createLink = screen.getByRole('link', { name: 'Create' });
    const createIcon = screen.getByTestId('animated-nav-icon-create');
    expect(createIcon.getAttribute('data-animate-on-hover')).toBe('false');

    fireEvent.mouseEnter(createLink);
    expect(animatedNavIconMocks.rocketStart).toHaveBeenCalledTimes(1);

    fireEvent.mouseLeave(createLink);
    expect(animatedNavIconMocks.rocketStop).toHaveBeenCalledTimes(1);

    // Recurring and Skills live in the System menu, not the permanent masthead.
    expect(screen.queryByRole('link', { name: 'Recurring' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Skills' })).toBeNull();
  });

  it('MM-1200 groups enabled non-primary destinations under the System menu', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    const navigation = screen.getByRole('navigation', { name: 'MoonMind navigation' });
    expect(Array.from(navigation.querySelectorAll('.route-nav-primary > a')).map((link) => link.textContent?.trim())).toEqual([
      'Workflows', 'Create',
    ]);
    expect(screen.queryByRole('link', { name: 'Recurring' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Skills' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Manifests' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Artifacts' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Security' })).toBeNull();

    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.click(trigger);
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('menuitem', { name: 'Recurring' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: 'Skills' })).toBeTruthy();
    expect(screen.getByText('Workflow resources')).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Manifests' })).toBeNull();
    expect(screen.getByRole('menuitem', { name: 'Artifacts' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: 'Security' }).getAttribute('href')).toBe('/security');
    const configuration = screen.getByText('Configuration').closest('.dashboard-system-menu-section');
    expect(configuration).not.toBeNull();
    expect(within(configuration as HTMLElement).getAllByRole('menuitem').map((item) => item.textContent?.trim())).toEqual([
      'Providers & Secrets', 'Operations',
    ]);
    expect(screen.getAllByText('Configuration')).toHaveLength(1);
    expect(screen.queryByRole('menuitem', { name: 'Remediation' })).toBeNull();

    const first = screen.getByRole('menuitem', { name: 'Recurring' });
    first.focus();
    fireEvent.keyDown(first, { key: 'End' });
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'Operations' }));
    fireEvent.keyDown(document.activeElement as Element, { key: 'Escape' });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(trigger);

    // No skew alert when the server does not report a drifted registry.
    expect(document.querySelector('[data-ui-version-skew]')).toBeNull();
  });

  it('leaves the page h1 to the routed page instead of the masthead wordmark', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const masthead = document.querySelector('.masthead');
    expect(masthead).not.toBeNull();
    expect(masthead?.querySelector('h1')).toBeNull();
    expect(screen.getByRole('link', { name: 'MoonMind workflows' })).toBeTruthy();
  });

  it('keeps the System menu usable when /api/ui/info fails', async () => {
    fetchSpy.mockImplementation(() => Promise.resolve({
      ok: false,
      status: 503,
      statusText: 'Service Unavailable',
      text: async () => 'down',
      json: async () => ({ detail: 'down' }),
    } as Response));

    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const trigger = await screen.findByRole('button', { name: 'System' }, { timeout: 10000 });
    fireEvent.click(trigger);
    expect(screen.getByRole('menuitem', { name: /Recurring/ })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: /Operations/ })).toBeTruthy();
  });

  it('keeps feature-gated navigation and raises a version-skew alert when the server destination registry drifts', async () => {
    // Reproduces the deployed regression where a stale JS bundle met a newer
    // API registry: the old behavior threw the whole uiInfo payload away, so
    // the System menu (which has no null-uiInfo fallback) silently vanished
    // while the primary links fell back to a stale layout. The skew must be
    // loud, and capability-gated navigation must keep working.
    const driftedDestinations = DASHBOARD_DESTINATIONS
      .map(({ page: _page, dataWidePanel: _wide, ...item }) => ({ ...item }))
      .map((item) => (item.key === 'recurring' ? { ...item, pathPatterns: ['/recurring'] } : item));

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({
          ok: true,
          json: async () => uiInfo({ buildId: '20990101.1', destinations: driftedDestinations }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: async () => 'Unhandled fetch',
      } as Response);
    });

    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toContain('Dashboard build mismatch');
    expect(banner.textContent).toContain('20990101.1');

    // uiInfo stays usable: the System menu and its feature-gated entries survive.
    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.click(trigger);
    expect(screen.getByRole('menuitem', { name: 'Skills' })).toBeTruthy();
    expect(screen.getByRole('menuitem', { name: 'Providers & Secrets' })).toBeTruthy();
  });

  it.each([
    ['/artifacts/example', 'Artifacts'],
    ['/observability/example', 'Artifacts'],
    ['/settings/providers-secrets', 'Settings'],
    ['/settings/operations', 'Settings'],
    ['/schedules', 'Recurring'],
    ['/schedules/nightly-build', 'Recurring'],
    ['/skills', 'Skills'],
    ['/skills/speckit-orchestrate', 'Skills'],
  ])('MM-1200 marks the System menu active and uses the correct trigger for child route %s', (path, label) => {
    renderWithClient(
      <MemoryRouter initialEntries={[path]}>
        <nav aria-label="Test navigation">
          <a href="/workflows">Workflows</a>
          <DashboardSystemMenu
            uiInfo={uiInfo({ features: { ...uiInfo().features, remediationCollection: true } })}
            mobileDrawerOpen={false}
          />
        </nav>
      </MemoryRouter>,
    );

    // Configuration children share one stable Settings trigger; other System
    // destinations retain their selected labels.
    const trigger = screen.getByRole('button', { name: label });
    expect(trigger.classList.contains('active')).toBe(true);
    expect(screen.queryByRole('button', { name: 'System' })).toBeNull();
    expect(screen.getByRole('link', { name: 'Workflows' }).classList.contains('active')).toBe(false);
    if (path.startsWith('/settings/') && path !== '/settings/provider-profiles') {
      expect(trigger.querySelector('.lucide-settings')).not.toBeNull();
      fireEvent.click(trigger);
      const activeLink = screen.getByRole('menuitem', {
        name: path.endsWith('providers-secrets')
          ? 'Providers & Secrets'
          : 'Operations',
      });
      expect(activeLink.getAttribute('aria-current')).toBe('page');
      expect(activeLink.classList.contains('active')).toBe(true);
    }
  });

  it.each([
    ['Enter', 'Recurring'],
    [' ', 'Recurring'],
    ['ArrowDown', 'Recurring'],
    ['ArrowUp', 'Operations'],
  ])('MM-1200 opens System with %s and focuses %s', async (key, expectedItem) => {
    renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu uiInfo={uiInfo()} mobileDrawerOpen={false} />
      </MemoryRouter>,
    );
    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.keyDown(trigger, { key });

    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: expectedItem })));
  });

  it('MM-1200 supports complete menu focus movement and closes on focus departure', async () => {
    renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu uiInfo={uiInfo()} mobileDrawerOpen={false} />
      </MemoryRouter>,
    );
    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.click(trigger);
    const first = screen.getByRole('menuitem', { name: 'Recurring' });
    const last = screen.getByRole('menuitem', { name: 'Operations' });
    first.focus();
    fireEvent.keyDown(first, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'Skills' }));
    fireEvent.keyDown(document.activeElement as Element, { key: 'ArrowUp' });
    expect(document.activeElement).toBe(first);
    fireEvent.keyDown(first, { key: 'End' });
    expect(document.activeElement).toBe(last);
    fireEvent.keyDown(last, { key: 'Home' });
    expect(document.activeElement).toBe(first);
    fireEvent.blur(first, { relatedTarget: document.body });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
  });

  it('MM-1200 routes selections client-side and closes on selection or outside click', () => {
    function LocationProbe() {
      return <output aria-label="Current path">{useLocation().pathname}</output>;
    }
    renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu uiInfo={uiInfo()} mobileDrawerOpen={false} />
        <LocationProbe />
      </MemoryRouter>,
    );
    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole('menuitem', { name: 'Providers & Secrets' }));
    expect(screen.getByRole('status', { name: 'Current path' }).textContent).toBe('/settings/providers-secrets');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(trigger);
    fireEvent.pointerDown(document.body);
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
  });

  it('MM-1200 renders enabled System children inline on mobile without a nested popover', () => {
    renderWithClient(
      <MemoryRouter initialEntries={['/settings/operations']}>
        <DashboardSystemMenu
          uiInfo={uiInfo({ features: { ...uiInfo().features, artifacts: false } })}
          mobileDrawerOpen
        />
      </MemoryRouter>,
    );
    const inline = screen.getByLabelText('System destinations');
    expect(inline.querySelector('[role="menu"]')).toBeNull();
    const configuration = within(inline).getByText('Configuration').closest('.dashboard-system-menu-section');
    expect(configuration).not.toBeNull();
    expect(within(configuration as HTMLElement).getAllByRole('link').map((link) => link.textContent?.trim())).toEqual([
      'Providers & Secrets', 'Operations',
    ]);
    expect(within(configuration as HTMLElement).getByRole('link', { name: 'Operations' }).getAttribute('aria-current')).toBe('page');
    // Recurring and Skills render as normal inline links, not a nested popover.
    expect(within(inline).getByRole('link', { name: 'Recurring' })).toBeTruthy();
    expect(within(inline).getByRole('link', { name: 'Skills' })).toBeTruthy();
    expect(within(inline).getByRole('link', { name: 'Security' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Manifests' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Artifacts' })).toBeNull();
  });

  it('labels the System trigger with Security on Security workspace routes', () => {
    renderWithClient(
      <MemoryRouter initialEntries={['/security/targets']}>
        <DashboardSystemMenu uiInfo={uiInfo()} mobileDrawerOpen={false} />
      </MemoryRouter>,
    );
    const trigger = screen.getByRole('button', { name: 'Security' });
    expect(trigger.classList.contains('active')).toBe(true);
    fireEvent.click(trigger);
    expect(screen.getByRole('menuitem', { name: 'Security' }).getAttribute('href')).toBe('/security');
  });

  it('MoonLadderStudios/MoonMind#3817 scopes the Configuration group to exposed children', () => {
    const features: Record<string, boolean> = { ...uiInfo().features };
    delete features.settingsOperations;
    renderWithClient(
      <MemoryRouter initialEntries={['/settings/providers-secrets']}>
        <DashboardSystemMenu uiInfo={uiInfo({ features })} mobileDrawerOpen={false} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Settings' }));
    expect(screen.getAllByText('Configuration')).toHaveLength(1);
    expect(screen.getByRole('menuitem', { name: 'Providers & Secrets' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Operations' })).toBeNull();
  });

  it('MoonLadderStudios/MoonMind#3817 omits an unexposed group and disables intentionally unavailable children', () => {
    const hiddenFeatures: Record<string, boolean> = { ...uiInfo().features };
    delete hiddenFeatures.settingsProvidersSecrets;
    delete hiddenFeatures.settingsInstance;
    delete hiddenFeatures.settingsOperations;
    const { unmount } = renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu uiInfo={uiInfo({ features: hiddenFeatures })} mobileDrawerOpen={false} />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'System' }));
    expect(screen.queryByText('Configuration')).toBeNull();
    unmount();

    renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu
          uiInfo={uiInfo({
            features: {
              ...hiddenFeatures,
              settingsOperations: false,
            },
          })}
          mobileDrawerOpen={false}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'System' }));
    expect(screen.getAllByText('Configuration')).toHaveLength(1);
    const unavailable = screen.getByRole('menuitem', { name: /Operations/ });
    expect(unavailable.tagName).toBe('SPAN');
    expect(unavailable.getAttribute('aria-disabled')).toBe('true');
    expect(unavailable.tabIndex).toBe(-1);
  });

  it('MoonLadderStudios/MoonMind#3817 includes unavailable destinations in keyboard focus movement', async () => {
    renderWithClient(
      <MemoryRouter initialEntries={['/workflows']}>
        <DashboardSystemMenu
          uiInfo={uiInfo({ features: { settingsOperations: false } })}
          mobileDrawerOpen={false}
        />
      </MemoryRouter>,
    );

    const trigger = screen.getByRole('button', { name: 'System' });
    fireEvent.keyDown(trigger, { key: 'ArrowDown' });
    const unavailable = await screen.findByRole('menuitem', { name: /Operations/ });
    await waitFor(() => expect(document.activeElement).toBe(unavailable));
    expect(unavailable.getAttribute('aria-disabled')).toBe('true');
  });

  it('MM-1192 traps mobile navigation focus, locks scrolling, and restores focus on Escape', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    const trigger = screen.getByRole('button', { name: 'Toggle navigation menu' });
    fireEvent.click(trigger);

    const workflowsLink = screen.getByRole('link', { name: 'Workflows' });
    const settingsLink = screen.getByRole('link', { name: 'Operations' });
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('button', { name: 'Close navigation menu' })).toBeTruthy();
    expect(document.body.style.overflow).toBe('hidden');
    expect(document.activeElement).toBe(workflowsLink);

    settingsLink.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(workflowsLink);

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('button', { name: 'Close navigation menu' })).toBeNull();
    expect(document.body.style.overflow).toBe('');
    expect(document.activeElement).toBe(trigger);
  });

  it('MM-1192 closes the mobile navigation backdrop and restores the trigger', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    const trigger = screen.getByRole('button', { name: 'Toggle navigation menu' });
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole('button', { name: 'Close navigation menu' }));

    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(document.body.style.overflow).toBe('');
    expect(document.activeElement).toBe(trigger);
  });

  it('MM-1192 clears mobile navigation modal state at the desktop breakpoint', async () => {
    let onChange: ((event: MediaQueryListEvent) => void) | undefined;
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn(() => ({
        matches: true,
        media: '(max-width: 1180px)',
        addEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => {
          onChange = listener;
        },
        removeEventListener: vi.fn(),
      })),
    });
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    const trigger = screen.getByRole('button', { name: 'Toggle navigation menu' });
    fireEvent.click(trigger);
    expect(document.body.style.overflow).toBe('hidden');

    onChange?.({ matches: false } as MediaQueryListEvent);

    await waitFor(() => {
      expect(trigger.getAttribute('aria-expanded')).toBe('false');
      expect(document.body.style.overflow).toBe('');
    });
    expect(screen.queryByRole('button', { name: 'Close navigation menu' })).toBeNull();
  });

  it('restores the saved list choice without rewriting it when leaving the full table for Create', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(screen.getByRole('link', { name: 'Create' }));

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
    });
    expect(window.location.pathname).toBe('/workflows/new');
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('sidebar');
  });

  it('keeps the saved No list choice when a workflow is opened from the full table', async () => {
    window.history.replaceState({}, '', '/workflows?source=temporal');
    updateDashboardPreferences({ workflowListDisplayMode: 'hidden' });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(screen.getByRole('link', { name: 'Mock workflow title' }));

    expect(await screen.findByText(/Workflow detail route loaded:/)).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');
    });
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('hidden');
  });

  it('renders dashboard alerts and lazy-loads the requested page component', async () => {
    window.history.replaceState({}, '', '/workflows');
    const payload: BootPayload = { page: 'dashboard', apiBase: '/api' };

    renderWithClient(<DashboardApp payload={payload} />);

    expect(await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Workflows' }).getAttribute('href')).toBe('/workflows');
    expect(document.querySelectorAll('.route-nav-icon')).toHaveLength(3);
    expect(screen.getByText('vtest-build')).toBeTruthy();
    expect(screen.queryByLabelText('Operational metrics')).toBeNull();
    await waitFor(() => {
      expect(document.querySelector('.panel--data-wide')).toBeTruthy();
      expect(document.querySelector('.dashboard-alerts-region')).toBeTruthy();
    });
  });

  it('MoonLadderStudios/MoonMind#4870 opens no update stream and leaves list refresh to the list query', async () => {
    window.history.replaceState({}, '', '/workflows');
    const eventSourceSpy = vi.fn();
    vi.stubGlobal('EventSource', eventSourceSpy);
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      if (String(input) === '/api/ui/info') {
        return Promise.resolve({
          ok: true,
          json: async () => uiInfo({
            dashboardConfig: { pollIntervalsMs: { list: 20, detail: 20, events: 20 } },
          }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, text: async () => '' } as Response);
    });
    const payload: BootPayload = { page: 'dashboard', apiBase: '/api' };

    try {
      const { queryClient } = renderWithClient(<DashboardApp payload={payload} />);
      const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
      expect(await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 })).toBeTruthy();
      await waitFor(() => expect(fetchSpy).toHaveBeenCalledWith('/api/ui/info', expect.anything()));

      // Several list poll intervals pass with no shell-level refresh owner.
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 100));
      });

      expect(eventSourceSpy).not.toHaveBeenCalled();
      expect(invalidateSpy).not.toHaveBeenCalled();
      expect(fetchSpy.mock.calls.some(([url]) => /stream/.test(String(url)))).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('renders one workflow list display radio group on covered workflow surfaces', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const group = screen.getByRole('radiogroup', { name: 'Workflow list display' });
    expect(group).toBeTruthy();
    const noList = screen.getByRole('radio', { name: 'No list' });
    const sidebarList = screen.getByRole('radio', { name: 'Sidebar list' });
    const fullTable = screen.getByRole('radio', { name: 'Full screen table' });
    expect(noList.getAttribute('aria-checked')).toBe('false');
    expect(sidebarList.getAttribute('aria-checked')).toBe('false');
    expect(fullTable.getAttribute('aria-checked')).toBe('true');
    expect(noList.getAttribute('aria-pressed')).toBeNull();
    expect(sidebarList.getAttribute('aria-pressed')).toBeNull();
    expect(fullTable.getAttribute('aria-pressed')).toBeNull();
    expect(noList.getAttribute('tabindex')).toBe('-1');
    expect(fullTable.getAttribute('tabindex')).toBe('0');
    expect(screen.queryByRole('button', { name: 'Close sidebar' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Open workflow sidebar' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Expand to full list' })).toBeNull();
  });

  it('keeps the full screen table selected when its radio is re-clicked on the workflows table', async () => {
    window.history.replaceState({}, '', '/workflows');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'mm:97d44980-355c-4300-96a7-0ad166440d95' });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });

    const tableButton = screen.getByRole('radio', { name: 'Full screen table' });
    expect(tableButton.getAttribute('aria-checked')).toBe('true');

    fireEvent.click(tableButton);

    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('false');
    expect(window.location.pathname).toBe('/workflows');
  });

  it('opens a visible workflow when sidebar mode is selected from the workflows table', async () => {
    window.history.replaceState({}, '', '/workflows?source=temporal');
    visibleItemsMock.workflows = ['mm:97d44980-355c-4300-96a7-0ad166440d95'];
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/mm%3A97d44980-355c-4300-96a7-0ad166440d95');
    });
    expect(await screen.findByText(/Workflow detail route loaded:/)).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
  });

  it('renders the Recurring list display selector on schedule routes and opens the first schedule in sidebar mode', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{
              id: 'schedule-one',
              version: 1,
              name: 'Daily recurring scan',
              enabled: true,
              cron: '0 9 * * *',
              timezone: 'UTC',
              nextRunAt: '2026-07-09T09:00:00Z',
              lastDispatchStatus: 'enqueued',
              target: {},
              policy: {},
            }],
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            id: 'schedule-one',
            version: 1,
            name: 'Daily recurring scan',
            description: 'Runs every morning.',
            enabled: true,
            cron: '0 9 * * *',
            timezone: 'UTC',
            nextRunAt: '2026-07-09T09:00:00Z',
            lastScheduledFor: '2026-07-08T09:00:00Z',
            lastDispatchStatus: 'enqueued',
            target: {},
            policy: {},
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' }, { timeout: 10000 })).toBeTruthy();
    expect(screen.getByRole('radiogroup', { name: 'Recurring list display' })).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Full table' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/schedule-one');
    });
    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    expect(screen.getByRole('complementary', { name: 'Recurring schedule navigation' })).toBeTruthy();
    expect(screen.getByRole('link', { name: /Daily recurring scan/ }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
  });

  function recurringSchedule(id: string, name: string) {
    return {
      id,
      version: 1,
      name,
      enabled: true,
      cron: '0 9 * * *',
      timezone: 'UTC',
      nextRunAt: '2026-07-09T09:00:00Z',
      lastDispatchStatus: 'enqueued',
      target: {},
      policy: {},
    };
  }

  // `filteredLists` maps an exact list URL to the rows that query returns;
  // every other list query returns `listItems`.
  function mockRecurringFetch(
    listItems: Array<ReturnType<typeof recurringSchedule>>,
    filteredLists: Record<string, Array<ReturnType<typeof recurringSchedule>>> = {},
  ) {
    const known = [...listItems, ...Object.values(filteredLists).flat()];
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      const filtered = filteredLists[url];
      if (filtered) {
        return Promise.resolve({ ok: true, json: async () => ({ items: filtered }) } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({ ok: true, json: async () => ({ items: listItems }) } as Response);
      }
      const detail = url.match(/^\/api\/recurring-workflows\/([^/?]+)$/);
      const item = detail ? known.find((entry) => entry.id === decodeURIComponent(detail[1] || '')) : null;
      if (item) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ ...item, description: 'Runs every morning.' }),
        } as Response);
      }
      if (/^\/api\/recurring-workflows\/[^/]+\/runs/.test(url)) {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
  }

  it('opens the first recurring schedule after the table has written its query to the URL', async () => {
    mockRecurringFetch([recurringSchedule('schedule-one', 'Daily recurring scan')]);
    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    await waitFor(() => {
      expect(window.location.search).toContain('limit=50');
    });
    const heading = screen.getByRole('heading', { name: 'Recurring Schedules' });
    // The URL write is router-owned and must not remount the page.
    expect(screen.getByRole('heading', { name: 'Recurring Schedules' })).toBe(heading);

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/schedule-one');
    });
    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    expect(screen.queryByText('Opening first recurring schedule...')).toBeNull();
  });

  it('opens the first schedule of the filtered Recurring table', async () => {
    mockRecurringFetch(
      [recurringSchedule('other-one', 'Unfiltered first'), recurringSchedule('paused-one', 'Paused scan')],
      {
        '/api/recurring-workflows?limit=50&sort=updatedAt&sortDir=desc&state=paused': [
          recurringSchedule('paused-one', 'Paused scan'),
        ],
      },
    );
    window.history.replaceState({}, '', '/schedules?state=paused');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('link', { name: /Paused scan/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/paused-one');
    });
  });

  it('keeps a pending first-schedule lookup through the canonical URL rewrite but not a new query', async () => {
    mockRecurringFetch([recurringSchedule('schedule-one', 'Daily recurring scan')]);
    const respond = fetchSpy.getMockImplementation()!;
    const held: Array<() => void> = [];
    fetchSpy.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith('/api/recurring-workflows?') && url.includes('schedule=nightly')) {
        return new Promise<Response>((resolve) => {
          held.push(() => resolve({
            ok: true,
            json: async () => ({ items: [recurringSchedule('nightly-one', 'Nightly scan')] }),
          } as Response));
        });
      }
      return respond(input, init);
    });
    window.history.replaceState({}, '', '/schedules?schedule=nightly');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));
    expect((await screen.findAllByText('Opening first recurring schedule...')).length).toBeGreaterThan(0);
    await waitFor(() => {
      expect(window.location.search).toContain('limit=50');
    });
    // A canonical rewrite of the same list, as the table makes after mount,
    // keeps the lookup pending.
    act(() => {
      navigateTo('/schedules?schedule=nightly&sortDir=desc&sort=updatedAt&limit=50', { replace: true });
    });
    await waitFor(() => {
      expect(window.location.search).toBe('?schedule=nightly&sortDir=desc&sort=updatedAt&limit=50');
    });
    expect(screen.getAllByText('Opening first recurring schedule...').length).toBeGreaterThan(0);

    // The Recurring navigation link selects the unfiltered list.
    act(() => {
      navigateTo('/schedules');
    });
    await waitFor(() => {
      expect(window.location.search).not.toContain('schedule=nightly');
    });
    await act(async () => {
      held.splice(0).forEach((release) => release());
    });

    await waitFor(() => {
      expect(screen.queryByText('Opening first recurring schedule...')).toBeNull();
    });
    expect(window.location.pathname).toBe('/schedules');
  });

  it('clears Recurring table filters when the Recurring navigation link drops them from the URL', async () => {
    mockRecurringFetch([recurringSchedule('schedule-one', 'Daily recurring scan')]);
    window.history.replaceState({}, '', '/schedules?schedule=nightly');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Schedule filter: nightly' }).length).toBeGreaterThan(0);
    const heading = screen.getByRole('heading', { name: 'Recurring Schedules' });

    // On a System route the menu trigger is labelled with the active destination.
    fireEvent.click(screen.getByRole('button', { name: 'Recurring' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Recurring' }));

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'Schedule filter: nightly' })).toBeNull();
    });
    expect(screen.getByRole('heading', { name: 'Recurring Schedules' })).toBe(heading);
    await waitFor(() => {
      expect(window.location.search).not.toContain('schedule=nightly');
    });
    const listCalls = fetchSpy.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith('/api/recurring-workflows'));
    expect(listCalls.at(-1)).not.toContain('schedule=nightly');
  });

  it('scrolls to the section named by a directly loaded URL once the lazy page renders it', async () => {
    const scrollIntoView = vi.fn();
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      mockRecurringFetch([recurringSchedule('schedule-one', 'Daily recurring scan')]);
      window.history.replaceState({}, '', '/schedules/schedule-one#schedule-runs');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

      await screen.findByRole('heading', { name: 'Daily recurring scan' });
      await waitFor(() => {
        expect(scrollIntoView).toHaveBeenCalled();
      });
      expect(scrollIntoView.mock.contexts.at(-1)).toBe(document.getElementById('schedule-runs'));
    } finally {
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });

  it('scrolls a recurring schedule section into view without remounting the detail page', async () => {
    const scrollIntoView = vi.fn();
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      mockRecurringFetch([recurringSchedule('schedule-one', 'Daily recurring scan')]);
      window.history.replaceState({}, '', '/schedules/schedule-one');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

      const heading = await screen.findByRole('heading', { name: 'Daily recurring scan' });
      fireEvent.click(screen.getByRole('link', { name: 'Runs' }));

      await waitFor(() => {
        expect(window.location.hash).toBe('#schedule-runs');
      });
      await waitFor(() => {
        expect(scrollIntoView).toHaveBeenCalled();
      });
      expect(scrollIntoView.mock.contexts.at(-1)).toBe(document.getElementById('schedule-runs'));
      expect(screen.getByRole('heading', { name: 'Daily recurring scan' })).toBe(heading);
    } finally {
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });

  it('MM-1149 renders mobile recurring schedule cards with standalone detail links and required facts', async () => {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query === '(max-width: 720px)',
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{
              id: 'schedule-one',
              version: 1,
              name: 'Daily recurring scan',
              enabled: true,
              cron: '0 9 * * *',
              timezone: 'UTC',
              nextRunAt: '2026-07-09T09:00:00Z',
              lastDispatchStatus: 'failed',
              lastDispatchError: 'Provider queue rejected the run',
              providerProfile: 'codex-daily',
              target: {
                kind: 'queue_task',
                job: { payload: {
                  repository: 'MoonLadderStudios/MoonMind',
                  task: { runtime: { model: 'gpt-6', effort: 'high' } },
                } },
              },
              policy: {},
            }],
          }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    const cardList = await screen.findByRole('list', { name: 'Recurring schedule cards' });
    expect(cardList.textContent).toContain('Daily recurring scan');
    expect(cardList.textContent).toContain('Needs attention');
    expect(cardList.textContent).toContain('Daily at 09:00');
    expect(cardList.textContent).toContain('UTC');
    expect(cardList.textContent).toContain('Next run');
    expect(cardList.textContent).toContain('Last result');
    expect(cardList.textContent).toContain('Unavailable');
    const setupFacts = [
      ['Provider Profile', 'codex-daily'],
      ['Repository', 'MoonLadderStudios/MoonMind'],
      ['Model', 'gpt-6'],
      ['Effort', 'high'],
    ] as const;
    for (const [label, value] of setupFacts) {
      expect(within(cardList).queryByText(label, { exact: true })).toBeNull();
      expect(within(cardList).queryByText(value, { exact: true })).toBeNull();
    }
    expect(cardList.querySelector('a')?.getAttribute('href')).toBe('/schedules/schedule-one');

    fireEvent.click(screen.getByRole('button', { name: 'View options' }));
    const options = screen.getByRole('dialog', { name: 'Schedule view options' });
    for (const [label] of setupFacts) {
      const checkbox = within(options).getByRole('checkbox', { name: label }) as HTMLInputElement;
      expect(checkbox.checked).toBe(false);
      fireEvent.click(checkbox);
    }
    fireEvent.click(within(options).getByRole('button', { name: 'Close' }));

    for (const [label, value] of setupFacts) {
      const fact = within(cardList).getByText(label, { exact: true }).closest('div')!;
      expect(within(fact).getByText(value, { exact: true })).toBeTruthy();
    }
    expect(cardList.textContent).toContain('Needs attention');
    expect(cardList.querySelector('a')?.getAttribute('href')).toBe('/schedules/schedule-one');
  });

  it('verifies remembered recurring IDs before opening sidebar mode from the schedules table', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows/stale-schedule') {
        return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{
              id: 'schedule-one',
              version: 1,
              name: 'Daily recurring scan',
              enabled: true,
              cron: '0 9 * * *',
              timezone: 'UTC',
              nextRunAt: '2026-07-09T09:00:00Z',
              lastDispatchStatus: 'enqueued',
              target: {},
              policy: {},
            }],
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            id: 'schedule-one',
            version: 1,
            name: 'Daily recurring scan',
            description: 'Runs every morning.',
            enabled: true,
            cron: '0 9 * * *',
            timezone: 'UTC',
            nextRunAt: '2026-07-09T09:00:00Z',
            lastScheduledFor: '2026-07-08T09:00:00Z',
            lastDispatchStatus: 'enqueued',
            target: {},
            policy: {},
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules/stale-schedule');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Recurring schedule not found.')).toBeTruthy();
    navigateTo('/schedules');
    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    expect(await screen.findByRole('link', { name: /Daily recurring scan/ })).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/schedule-one');
    });
    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    expect(fetchSpy.mock.calls.some(([url]) => String(url) === '/api/recurring-workflows/stale-schedule')).toBe(true);
  });

  function mockSkillsCatalogFetch(skillIds: string[], uiInfoOverrides: Record<string, unknown> = {}) {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo(uiInfoOverrides) } as Response);
      }
      if (url === '/api/workflows/skills') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: { worker: skillIds },
            legacyItems: skillIds.map((id) => ({ id })),
          }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
  }

  function storedDashboardPreferences(): Record<string, unknown> {
    const raw = window.localStorage.getItem('moonmind.dashboard.preferences');
    const parsed = raw ? JSON.parse(raw) : {};
    return (parsed.preferences ?? {}) as Record<string, unknown>;
  }

  it('renders one Skills list display radio group on skill routes and opens the first skill in sidebar mode', async () => {
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver']);
    
    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    const group = screen.getByRole('radiogroup', { name: 'Skills list display' });
    expect(screen.getAllByRole('radiogroup')).toHaveLength(1);
    expect(screen.queryByRole('radiogroup', { name: 'Workflow list display' })).toBeNull();
    expect(screen.queryByRole('radiogroup', { name: 'Recurring list display' })).toBeNull();
    expect(within(group).getByRole('radio', { name: 'Full table' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(within(group).getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/skills/speckit-orchestrate');
    });
    expect(await screen.findByText('Skills list display: sidebar')).toBeTruthy();

    const prefs = storedDashboardPreferences();
    expect(prefs.skillsListDisplayMode).toBe('sidebar');
    expect(prefs.lastSelectedSkillId).toBe('speckit-orchestrate');
    // Skills mode changes never touch the Workflow or Recurring preferences.
    expect(prefs.workflowListDisplayMode).toBe('sidebar');
    expect(prefs.recurringListDisplayMode).toBe('table');
  });

  it('mounts the green Create New Skill button in the masthead to the right of System on skill routes', async () => {
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver']);

    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();

    const createButton = screen.getByRole('button', { name: 'Create New Skill' });
    expect(createButton.classList.contains('skills-create-nav-button')).toBe(true);

    // It lives in the masthead route-nav, immediately after the System dropdown.
    const systemMenu = document.querySelector<HTMLElement>('.dashboard-system-menu')!;
    expect(systemMenu).toBeTruthy();
    expect(createButton.closest('.route-nav')).toBe(systemMenu.closest('.route-nav'));
    expect(
      systemMenu.compareDocumentPosition(createButton) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    // Clicking it asks the Skills page to open its create drawer via the window
    // event (the drawer is owned by the Skills page, not the masthead).
    const handler = vi.fn();
    window.addEventListener(SKILLS_CREATE_REQUEST_EVENT, handler);
    fireEvent.click(createButton);
    window.removeEventListener(SKILLS_CREATE_REQUEST_EVENT, handler);
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('does not mount the Create New Skill button off skill routes', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Workflow list route loaded', {}, { timeout: 10000 });
    expect(screen.queryByRole('button', { name: 'Create New Skill' })).toBeNull();
  });

  it('does not mount the Create New Skill button when the skills feature is disabled', async () => {
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver'], {
      features: { ...uiInfo().features, skills: false },
    });

    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    // The skills page still renders for the route, but the masthead create
    // affordance must stay hidden while the skills feature flag is off.
    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Create New Skill' })).toBeNull();
  });

  it('opens a remembered skill from /skills and clears a stale remembered skill before fallback', async () => {
    window.localStorage.setItem('moonmind.dashboard.preferences', JSON.stringify({
      version: 3,
      preferences: { skillsListDisplayMode: 'table', lastSelectedSkillId: 'ghost-skill' },
    }));
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver']);
    
    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/skills/speckit-orchestrate');
    });
    expect(await screen.findByText('Skills list display: hidden')).toBeTruthy();
    const prefs = storedDashboardPreferences();
    expect(prefs.lastSelectedSkillId).toBe('speckit-orchestrate');
    expect(prefs.skillsListDisplayMode).toBe('hidden');
  });

  it('opens the first skill of the filtered catalog table and drops a remembered skill it hides', async () => {
    window.localStorage.setItem('moonmind.dashboard.preferences', JSON.stringify({
      version: 3,
      preferences: { skillsListDisplayMode: 'table', lastSelectedSkillId: 'speckit-orchestrate' },
    }));
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver', 'pr-review']);
    visibleItemsMock.skills = ['pr-resolver', 'pr-review'];

    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/skills/pr-resolver');
    });
    expect(storedDashboardPreferences().lastSelectedSkillId).toBe('pr-resolver');
  });

  it('opens a still-valid remembered skill instead of the first visible row', async () => {
    window.localStorage.setItem('moonmind.dashboard.preferences', JSON.stringify({
      version: 3,
      preferences: { skillsListDisplayMode: 'table', lastSelectedSkillId: 'pr-resolver' },
    }));
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver']);
    
    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/skills/pr-resolver');
    });
  });

  it('keeps an empty skills catalog on the table with an accessible status message', async () => {
    mockSkillsCatalogFetch([]);
    
    window.history.replaceState({}, '', '/skills');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    const group = screen.getByRole('radiogroup', { name: 'Skills list display' });
    fireEvent.click(within(group).getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(within(group).getByRole('status').textContent).toBe('No skill to open.');
    });
    expect(window.location.pathname).toBe('/skills');
    expect(within(group).getByRole('radio', { name: 'Full table' }).getAttribute('aria-checked')).toBe('true');
  });

  it('switches Skills detail between hidden and full-table modes without guessing routes', async () => {
    mockSkillsCatalogFetch(['speckit-orchestrate', 'pr-resolver']);
    
    window.history.replaceState({}, '', '/skills/pr-resolver');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    // A direct detail visit coerces the persisted table default to sidebar
    // instead of redirecting away from the requested skill.
    expect(await screen.findByText('Skills list display: sidebar')).toBeTruthy();
    expect(window.location.pathname).toBe('/skills/pr-resolver');

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));
    expect(await screen.findByText('Skills list display: hidden')).toBeTruthy();
    expect(window.location.pathname).toBe('/skills/pr-resolver');
    expect(storedDashboardPreferences().skillsListDisplayMode).toBe('hidden');
    expect(storedDashboardPreferences().lastSelectedSkillId).toBe('pr-resolver');

    fireEvent.click(screen.getByRole('radio', { name: 'Full table' }));
    await waitFor(() => {
      expect(window.location.pathname).toBe('/skills');
    });
    expect(await screen.findByText('Skills list display: table')).toBeTruthy();
  });

  it('switches Recurring detail between full table and hidden-list modes', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{
              id: 'schedule-one',
              version: 1,
              name: 'Daily recurring scan',
              enabled: true,
              cron: '0 9 * * *',
              timezone: 'UTC',
              nextRunAt: '2026-07-09T09:00:00Z',
              lastDispatchStatus: 'enqueued',
              target: {},
              policy: {},
            }],
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            id: 'schedule-one',
            version: 1,
            name: 'Daily recurring scan',
            description: 'Runs every morning.',
            enabled: true,
            cron: '0 9 * * *',
            timezone: 'UTC',
            nextRunAt: '2026-07-09T09:00:00Z',
            lastScheduledFor: '2026-07-08T09:00:00Z',
            lastDispatchStatus: 'enqueued',
            target: {},
            policy: {},
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules/schedule-one');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    expect(screen.getByRole('complementary', { name: 'Recurring schedule navigation' })).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));
    expect(window.location.pathname).toBe('/schedules/schedule-one');
    await waitFor(() => {
      expect(screen.queryByRole('complementary', { name: 'Recurring schedule navigation' })).toBeNull();
    });
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');

    fireEvent.click(screen.getByRole('radio', { name: 'Full table' }));
    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules');
    });
    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Full table' }).getAttribute('aria-checked')).toBe('true');
  });

  it('MM-1150 restores deterministic focus after keyboard-driven Recurring mode switches', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{
              id: 'schedule-one',
              version: 1,
              name: 'Daily recurring scan',
              enabled: true,
              cron: '0 9 * * *',
              timezone: 'UTC',
              nextRunAt: '2026-07-09T09:00:00Z',
              lastDispatchStatus: 'enqueued',
              target: {},
              policy: {},
            }],
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            id: 'schedule-one',
            version: 1,
            name: 'Daily recurring scan',
            description: 'Runs every morning.',
            enabled: true,
            cron: '0 9 * * *',
            timezone: 'UTC',
            nextRunAt: '2026-07-09T09:00:00Z',
            lastScheduledFor: '2026-07-08T09:00:00Z',
            lastDispatchStatus: 'enqueued',
            target: {},
            policy: {},
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();
    const tableRadio = screen.getByRole('radio', { name: 'Full table' });
    tableRadio.focus();
    fireEvent.keyDown(tableRadio, { key: 'ArrowLeft' });

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/schedule-one');
    });
    await waitFor(() => {
      const sidebarRow = document.querySelector('[data-recurring-sidebar-row-focus="schedule-one"]');
      expect(sidebarRow).toBeTruthy();
      expect(document.activeElement).toBe(sidebarRow);
    });
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');

    let sidebarRadio = screen.getByRole('radio', { name: 'Sidebar list' });
    sidebarRadio.focus();
    fireEvent.keyDown(sidebarRadio, { key: 'ArrowLeft' });

    const detailHeading = await screen.findByRole('heading', { name: 'Daily recurring scan' });
    await waitFor(() => {
      expect(document.activeElement).toBe(detailHeading);
    });
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');

    const hiddenRadio = screen.getByRole('radio', { name: 'No list' });
    hiddenRadio.focus();
    fireEvent.keyDown(hiddenRadio, { key: 'ArrowRight' });

    await waitFor(() => {
      const sidebarRow = document.querySelector('[data-recurring-sidebar-row-focus="schedule-one"]');
      expect(sidebarRow).toBeTruthy();
      expect(document.activeElement).toBe(sidebarRow);
    });
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');

    sidebarRadio = screen.getByRole('radio', { name: 'Sidebar list' });
    sidebarRadio.focus();
    fireEvent.keyDown(sidebarRadio, { key: 'ArrowRight' });

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules');
    });
    const selectedTableRow = await screen.findByRole('link', { name: 'Daily recurring scan' });
    await waitFor(() => {
      expect(document.activeElement).toBe(selectedTableRow);
    });
    expect(screen.getByRole('radio', { name: 'Full table' }).getAttribute('aria-checked')).toBe('true');
  });

  // MM-1145: persistence + reseeding of the Recurring list display mode and the
  // last-selected definition (dashboard preferences), and honoring a persisted
  // `hidden` on a direct `/schedules/{definitionId}` visit.
  const recurringScheduleRow = (id: string, name: string) => ({
    id,
    version: 1,
    name,
    enabled: true,
    cron: '0 9 * * *',
    timezone: 'UTC',
    nextRunAt: '2026-07-09T09:00:00Z',
    lastDispatchStatus: 'enqueued',
    target: {},
    policy: {},
  });
  const recurringScheduleDetail = (id: string, name: string) => ({
    ...recurringScheduleRow(id, name),
    description: 'Runs every morning.',
    lastScheduledFor: '2026-07-08T09:00:00Z',
  });

  it('MM-1145 honors a persisted hidden recurring mode on a direct detail visit', async () => {
    updateDashboardPreferences({ recurringListDisplayMode: 'hidden' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [recurringScheduleRow('schedule-one', 'Daily recurring scan')] }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => recurringScheduleDetail('schedule-one', 'Daily recurring scan'),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules/schedule-one');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    // A persisted `hidden` is honored on a direct detail visit: the sidebar list
    // is not mounted (contrast with the sidebar-default direct-visit test above).
    expect(screen.queryByRole('complementary', { name: 'Recurring schedule navigation' })).toBeNull();
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');
  });

  it('MM-1145 reseeds the remembered recurring definition and opens it when switching to sidebar', async () => {
    updateDashboardPreferences({ lastSelectedDefinitionId: 'remembered-schedule' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        // A different first-visible row proves the remembered ID was preferred.
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [
              recurringScheduleRow('schedule-one', 'Daily recurring scan'),
              recurringScheduleRow('remembered-schedule', 'Remembered schedule'),
            ],
          }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/remembered-schedule') {
        return Promise.resolve({
          ok: true,
          json: async () => recurringScheduleDetail('remembered-schedule', 'Remembered schedule'),
        } as Response);
      }
      if (url === '/api/recurring-workflows/remembered-schedule/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/remembered-schedule');
    });
    expect(await screen.findByRole('heading', { name: 'Remembered schedule' })).toBeTruthy();
    // The mode and remembered definition are persisted for the next reload.
    expect(readDashboardPreferences().recurringListDisplayMode).toBe('sidebar');
    expect(readDashboardPreferences().lastSelectedDefinitionId).toBe('remembered-schedule');
  });

  it('MM-1145 discards an unauthorized persisted remembered definition and opens the first visible schedule', async () => {
    updateDashboardPreferences({ lastSelectedDefinitionId: 'stale-schedule' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows/stale-schedule') {
        return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [recurringScheduleRow('schedule-one', 'Daily recurring scan')] }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => recurringScheduleDetail('schedule-one', 'Daily recurring scan'),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Recurring Schedules' })).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/schedules/schedule-one');
    });
    // The stale remembered definition is not in the visible list, so it is
    // dropped in favor of the first visible schedule without being requested.
    expect(
      fetchSpy.mock.calls.some(([url]) => String(url) === '/api/recurring-workflows/stale-schedule'),
    ).toBe(false);
    expect(window.location.pathname).not.toBe('/schedules/stale-schedule');
    expect(readDashboardPreferences().lastSelectedDefinitionId).toBe('schedule-one');
  });

  it('MM-1145 persists the recurring mode and remembered definition when switching modes on a detail visit', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [recurringScheduleRow('schedule-one', 'Daily recurring scan')] }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => recurringScheduleDetail('schedule-one', 'Daily recurring scan'),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules/schedule-one');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    // Visiting a detail route remembers the definition for the next reload.
    expect(readDashboardPreferences().lastSelectedDefinitionId).toBe('schedule-one');

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(readDashboardPreferences().recurringListDisplayMode).toBe('hidden');
    });
    expect(window.location.pathname).toBe('/schedules/schedule-one');
    expect(readDashboardPreferences().lastSelectedDefinitionId).toBe('schedule-one');
  });

  it('MM-1145 refreshes the recurring mode on a preference change so a reset default replaces a stale mode', async () => {
    // Seed a persisted `hidden` and open a detail route directly so the shell
    // seeds that stale mode into local state on mount.
    updateDashboardPreferences({ recurringListDisplayMode: 'hidden' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/recurring-workflows' || url.startsWith('/api/recurring-workflows?')) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [recurringScheduleRow('schedule-one', 'Daily recurring scan')] }),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one') {
        return Promise.resolve({
          ok: true,
          json: async () => recurringScheduleDetail('schedule-one', 'Daily recurring scan'),
        } as Response);
      }
      if (url === '/api/recurring-workflows/schedule-one/runs?limit=200') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });

    window.history.replaceState({}, '', '/schedules/schedule-one');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { name: 'Daily recurring scan' })).toBeTruthy();
    // The persisted `hidden` is honored on load: no sidebar list is mounted.
    expect(screen.queryByRole('complementary', { name: 'Recurring schedule navigation' })).toBeNull();
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');

    // Resetting preferences (for example from another route in the same SPA
    // session, or a `storage` event from another tab) fires the change event.
    // The shell must refresh the recurring mode from storage so the reset default
    // replaces the stale `hidden` without a full reload; on a detail route the
    // route-owned default is `sidebar`.
    act(() => {
      resetDashboardPreferences();
    });

    expect(
      await screen.findByRole('complementary', { name: 'Recurring schedule navigation' }),
    ).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
  });

  it('hides the workflow list display control on unsupported routes', async () => {
    window.history.replaceState({}, '', '/settings');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await screen.findByText('Worker snapshot: /api/system/worker-pause');

    expect(screen.queryByRole('radiogroup', { name: 'Workflow list display' })).toBeNull();
  });

  it.each([
    '/settings/',
    '/settings/providers-secrets/',
    '/settings/operations/',
  ])(
    'MoonLadderStudios/MoonMind#3816 mounts the route-owned Settings page for the trailing-slash direct load %s',
    async (path) => {
      window.history.replaceState({}, '', path);
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

      expect(await screen.findByText('Worker snapshot: /api/system/worker-pause')).toBeTruthy();
      expect(screen.queryByText('Unknown dashboard page:')).toBeNull();
      // A trailing slash is a canonical route, not an unknown Settings alias, so
      // it is never rewritten back to the /settings entry point.
      expect(window.location.pathname).toBe(path);
    },
  );

  it.each(['/settings/instance', '/settings/user-workspace'])('preserves authorization detail through retired %s', async (path) => {
    window.history.replaceState({}, '', `${path}?authorizationRef=auth-123&scope=user#assessment-authorizations`);
    renderWithClient(<DashboardApp payload={{page: 'dashboard', apiBase: '/api'}} />);
    await waitFor(() => expect(window.location.pathname).toBe('/security/targets'));
    expect(window.location.search).toBe('?authorizationRef=auth-123');
    expect(window.location.hash).toBe('#assessment-authorizations');
  });

  it.each(['/settings/instance', '/settings/user-workspace'])('redirects retired %s to advanced controls', async (path) => {
    window.history.replaceState({}, '', path);
    renderWithClient(<DashboardApp payload={{page: 'dashboard', apiBase: '/api'}} />);
    await waitFor(() => expect(window.location.pathname).toBe('/settings/operations'));
    expect(window.location.hash).toBe('#advanced');
  });

  it('MoonLadderStudios/MoonMind#3816 sends an unknown Settings alias back to the entry point', async () => {
    window.history.replaceState({}, '', '/settings/provider-profiles/?runtime=codex');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    await waitFor(() => expect(window.location.pathname).toBe('/settings'));
    expect(window.location.search).toBe('');
  });

  it('does not register a dashboard proposal review page for MM-859', async () => {
    window.history.replaceState({}, '', '/proposals');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Unknown dashboard page:')).toBeTruthy();
    expect(screen.getByText('/proposals')).toBeTruthy();
    expect(screen.getByRole('heading', { level: 1, name: 'Page not found' })).toBeTruthy();
    expect(document.title).toBe('Page not found | MoonMind');
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/proposals'))).toBe(false);
  });

  it('normalizes stale boot layout data from the client route table (MM-960)', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(
      <DashboardApp
        payload={{
          page: 'dashboard',
          apiBase: '/api',
          initialData: { layout: { dataWidePanel: 'wide' } },
        } as unknown as BootPayload}
      />,
    );

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(document.querySelector('.panel--data-wide')).toBeTruthy();
    expect(screen.queryByText('Dashboard configuration error')).toBeNull();
  });

  it('routes percent-encoded workflow detail IDs through the shared shell', async () => {
    const encodedPath = '/workflows/mm%3A97d44980-355c-4300-96a7-0ad166440d95';
    window.history.replaceState({}, '', encodedPath);

    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(
      await screen.findByText(`Workflow detail route loaded: ${encodedPath}`),
    ).toBeTruthy();
    expect(screen.queryByText(/Unknown dashboard page:/i)).toBeNull();
    expect(document.querySelector('.panel--data-wide')).toBeTruthy();
  });

  it('clears a route error when the operator navigates to another workflow', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      window.history.replaceState({}, '', '/workflows/crash-route');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

      expect(await screen.findByText('This page failed to load')).toBeTruthy();

      navigateTo('/workflows/healthy-route');

      expect(await screen.findByText('Workflow detail route loaded: /workflows/healthy-route')).toBeTruthy();
      expect(screen.queryByText('This page failed to load')).toBeNull();
    } finally {
      consoleErrorSpy.mockRestore();
    }
  });

  it('clears a route error when the Create page switches mode on the same path', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      window.history.replaceState({}, '', '/workflows/new?rerunExecutionId=crash-mode&mode=edit');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

      expect(await screen.findByText('This page failed to load')).toBeTruthy();

      navigateTo('/workflows/new');

      expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
      expect(screen.queryByText('This page failed to load')).toBeNull();
    } finally {
      consoleErrorSpy.mockRestore();
    }
  });

  describe('window scroll on navigation', () => {
    let scrollToSpy: MockInstance;

    function setWindowScrollY(value: number) {
      Object.defineProperty(window, 'scrollY', { configurable: true, writable: true, value });
    }

    beforeEach(() => {
      scrollToSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {
        setWindowScrollY(0);
      });
    });

    afterEach(() => {
      scrollToSpy.mockRestore();
      setWindowScrollY(0);
    });

    it('starts a newly opened detail at the top of the page', async () => {
      window.history.replaceState({}, '', '/workflows?source=temporal');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
      expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();

      setWindowScrollY(900);
      fireEvent.click(screen.getByRole('link', { name: 'Mock workflow title' }));

      expect(await screen.findByText(/Workflow detail route loaded:/)).toBeTruthy();
      expect(scrollToSpy).toHaveBeenCalledWith(0, 0);
    });

    it('leaves Back/Forward scroll to the browser', async () => {
      window.history.replaceState({}, '', '/workflows?source=temporal');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
      expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
      fireEvent.click(screen.getByRole('link', { name: 'Mock workflow title' }));
      expect(await screen.findByText(/Workflow detail route loaded:/)).toBeTruthy();

      scrollToSpy.mockClear();
      setWindowScrollY(700);
      act(() => {
        window.history.back();
      });

      expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
      expect(window.location.pathname).toBe('/workflows');
      expect(scrollToSpy).not.toHaveBeenCalled();
    });

    it('does not reset the window for a link to a hash target', async () => {
      window.history.replaceState({}, '', '/workflows?source=temporal');
      renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);
      expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();

      setWindowScrollY(900);
      navigateTo('/workflows/hash-route#steps');

      expect(await screen.findByText('Workflow detail route loaded: /workflows/hash-route')).toBeTruthy();
      expect(scrollToSpy).not.toHaveBeenCalled();
    });
  });

  it('MM-1029 intercepts dashboard links and changes routes without a document navigation', async () => {
    window.history.replaceState({}, '', '/workflows/new');

    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    const shellPanel = document.querySelector('.panel');
    const startLink = screen.getByRole('link', { name: 'Create' });
    const workflowsLink = screen.getByRole('link', { name: 'Workflows' });
    expect(startLink.getAttribute('aria-current')).toBe('page');
    expect(workflowsLink.getAttribute('aria-current')).toBeNull();
    expect(startLink.classList.contains('active')).toBe(true);
    expect(workflowsLink.classList.contains('active')).toBe(false);

    fireEvent.click(workflowsLink);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(document.querySelector('.panel')).toBe(shellPanel);
    expect(window.location.pathname).toBe('/workflows');
    expect(screen.getByRole('link', { name: 'Workflows' }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: 'Workflows' }).classList.contains('active')).toBe(true);
  });

  it('waits for UI info before mounting the workflow start route', async () => {
    window.history.replaceState({}, '', '/workflows/new');
    let resolveUiInfo: (response: Response) => void = () => {};
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return new Promise<Response>((resolve) => {
          resolveUiInfo = resolve;
        });
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: async () => 'Unhandled fetch',
      } as Response);
    });

    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByRole('heading', { level: 1, name: 'Loading MoonMind...' })).toBeTruthy();
    expect(screen.queryByText('Workflow start route loaded')).toBeNull();

    resolveUiInfo({
      ok: true,
      json: async () => uiInfo({ dashboardConfig: { defaultRepository: 'MoonLadderStudios/MoonMind' } }),
    } as Response);

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    expect(screen.getByText('Workflow start default repository: MoonLadderStudios/MoonMind')).toBeTruthy();
  });

  it('MM-1121 keeps sidebar mode on the Create route', async () => {
    window.history.replaceState({}, '', '/workflows/new?source=temporal');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
    await waitFor(() => {
      expect(document.querySelector('.panel--data-wide')).toBeTruthy();
    });

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');
    expect(window.location.pathname).toBe('/workflows/new');

    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));
    expect(screen.getByRole('radio', { name: 'Sidebar list' }).getAttribute('aria-checked')).toBe('true');
    expect(window.location.pathname).toBe('/workflows/new');
    expect(window.location.search).toBe('?source=temporal');
  });

  it('maps a persisted table mode to hidden on the Create route without rewriting it', async () => {
    window.history.replaceState({}, '', '/workflows/new?source=temporal');
    updateDashboardPreferences({ workflowListDisplayMode: 'table' });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('table');
  });

  it('preserves the Create hidden mode when preferences change', async () => {
    window.history.replaceState({}, '', '/workflows');
    updateDashboardPreferences({ workflowListDisplayMode: 'hidden' });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('link', { name: 'Create' }));

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');

    updateDashboardPreferences({ lastSelectedWorkflowId: 'preference-sync' });

    await waitFor(() => {
      expect(screen.getByRole('radio', { name: 'No list' }).getAttribute('aria-checked')).toBe('true');
    });
  });

  it('MM-1029 navigateTo uses the SPA route event for dashboard-internal URLs', async () => {
    window.history.replaceState({}, '', '/workflows/new');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow start route loaded')).toBeTruthy();

    navigateTo('/workflows?source=temporal');

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(window.location.pathname).toBe('/workflows');
    expect(window.location.search).toBe('?source=temporal');
  });

  it('MM-1061 keeps the workflows workspace parent mounted across list-to-detail SPA navigation', async () => {
    window.history.replaceState({}, '', '/workflows?source=temporal');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    const workspace = screen.getByTestId('workflows-workspace-route');

    fireEvent.click(screen.getByRole('link', { name: 'Mock workflow title' }));

    expect(
      await screen.findByText(
        'Workflow detail route loaded: /workflows/mm%3A97d44980-355c-4300-96a7-0ad166440d95',
      ),
    ).toBeTruthy();
    expect(screen.getByTestId('workflows-workspace-route')).toBe(workspace);
    expect(window.location.pathname).toBe('/workflows/mm%3A97d44980-355c-4300-96a7-0ad166440d95');
    expect(window.location.search).toBe('?source=temporal');
  });

  it('MM-1029 loads instance Settings operational config during SPA navigation', async () => {
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({
          ok: true,
          json: async () => uiInfo({
            workerPause: { get: '/api/system/worker-pause' },
          }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        text: async () => 'Unhandled fetch',
      } as Response);
    });
    window.history.replaceState({}, '', '/workflows');

    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'System' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Providers & Secrets' }));

    expect(
      await screen.findByText('Worker snapshot: /api/system/worker-pause'),
    ).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/ui/info',
      expect.objectContaining({ credentials: 'same-origin' }),
    );
  });

  it('MM-1061 updates workflow detail routes inside the shared workspace component', async () => {
    window.history.replaceState({}, '', '/workflows/first/debug');

    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow detail route loaded: /workflows/first/debug')).toBeTruthy();

    navigateTo('/workflows/second');

    expect(await screen.findByText('Workflow detail route loaded: /workflows/second')).toBeTruthy();
    expect(screen.queryByText('Workflow detail route loaded: /workflows/first/debug')).toBeNull();
  });

  it('MM-1113 opens the remembered workflow when it is in the visible list', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=completed&limit=50');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'remembered-123' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=50&stateIn=completed') {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [{ workflowId: 'first-completed' }, { workflowId: 'remembered-123' }] }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fetchSpy.mockClear();

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/remembered-123');
    });
    expect(window.location.search).toContain('stateIn=completed');
    expect(window.location.search).toContain('limit=50');
    expect(window.location.search).toContain('source=temporal');
    expect(fetchSpy).toHaveBeenCalledWith('/api/executions?source=temporal&pageSize=50&stateIn=completed');
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/executions/remembered-123'))).toBe(false);
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('hidden');
  });

  it('drops a remembered workflow that the filtered list does not show and opens its first row', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'remembered-completed' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      // The remembered workflow is authorized, just not in the FAILED list.
      if (url === '/api/executions/remembered-completed?source=temporal') {
        return Promise.resolve({ ok: true, json: async () => ({ workflowId: 'remembered-completed' }) } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=failed') {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [{ workflowId: 'failed-1' }, { workflowId: 'failed-2' }] }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/failed-1');
    });
    expect(readDashboardPreferences().lastSelectedWorkflowId).toBe('failed-1');
  });

  it('opens the first row the workflow table shows, in its sort order, without refetching', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'not-on-this-page' });
    visibleItemsMock.workflows = ['sorted-first', 'sorted-second'];
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fetchSpy.mockClear();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/sorted-first');
    });
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/executions'))).toBe(false);
  });

  it('returns to the full table when the visible workflow list has nothing to open', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'missing-workflow' });
    visibleItemsMock.workflows = [];
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    expect(await screen.findByText('No workflow to open.')).toBeTruthy();
    expect(window.location.pathname).toBe('/workflows');
    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');
    // The explicit choice is still saved for the next time there is a workflow to open.
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('sidebar');
  });

  it('ignores a pending first-workflow lookup after the Workflows nav link clears the query', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    let releaseLookup: (() => void) | null = null;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=failed') {
        return new Promise<Response>((resolve) => {
          releaseLookup = () => resolve({
            ok: true,
            json: async () => ({ items: [{ workflowId: 'failed-1' }] }),
          } as Response);
        });
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));
    await waitFor(() => expect(releaseLookup).not.toBeNull());
    fireEvent.click(screen.getByRole('link', { name: 'MoonMind workflows' }));
    await waitFor(() => expect(window.location.search).toBe(''));
    await act(async () => {
      releaseLookup!();
    });

    await waitFor(() => expect(screen.queryByText('Opening first workflow...')).toBeNull());
    expect(window.location.pathname).toBe('/workflows');
    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');
  });

  it('MM-1113 keeps a route-selected workflow when switching detail-compatible modes', async () => {
    window.history.replaceState({}, '', '/workflows/route-123?stateIn=failed&limit=10');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'remembered-123' });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow detail route loaded: /workflows/route-123')).toBeTruthy();
    fetchSpy.mockClear();

    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(readDashboardPreferences().workflowListDisplayMode).toBe('hidden');
    });
    expect(window.location.pathname).toBe('/workflows/route-123');
    expect(window.location.search).toBe('?stateIn=failed&limit=10');
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/executions/remembered-123'))).toBe(false);
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/executions?'))).toBe(false);
  });

  it('MoonLadderStudios/MoonMind#2738 expands a workflow detail route to the same collection table with stable query context', async () => {
    window.history.replaceState(
      {},
      '',
      '/workflows/route-123?source=temporal&stateIn=failed&limit=10&token=secret',
    );
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow detail route loaded: /workflows/route-123')).toBeTruthy();
    fetchSpy.mockClear();

    fireEvent.click(screen.getByRole('radio', { name: 'Full screen table' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows');
    });
    expect(window.location.search).toContain('source=temporal');
    expect(window.location.search).toContain('stateIn=failed');
    expect(window.location.search).toContain('limit=10');
    expect(window.location.search).not.toContain('token=secret');
    expect(window.location.search).not.toContain('route-123');
    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'Full screen table' }).getAttribute('aria-checked')).toBe('true');
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('table');
    expect(fetchSpy.mock.calls.some(([url]) => String(url).startsWith('/api/executions?'))).toBe(false);
  });

  it('MM-1113 resolves the first row from the exact current list query context', async () => {
    window.history.replaceState(
      {},
      '',
      '/workflows?stateIn=completed&source=temporal&limit=50&nextPageToken=cursor-1&repoIn=MoonLadderStudios%2FMoonMind&targetRuntime=codex_cli&sort=updatedAt',
    );
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (
        url ===
        '/api/executions?source=temporal&pageSize=50&stateIn=completed&nextPageToken=cursor-1&repoIn=MoonLadderStudios%2FMoonMind&targetRuntime=codex_cli'
      ) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [{ workflowId: 'first-query-row', title: 'First query row' }] }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/first-query-row');
    });
    expect(fetchSpy).toHaveBeenCalledWith(
      '/api/executions?source=temporal&pageSize=50&stateIn=completed&nextPageToken=cursor-1&repoIn=MoonLadderStudios%2FMoonMind&targetRuntime=codex_cli',
    );
    expect(window.location.search).toContain('stateIn=completed');
    expect(window.location.search).toContain('source=temporal');
    expect(window.location.search).toContain('limit=50');
    expect(window.location.search).toContain('nextPageToken=cursor-1');
    expect(window.location.search).not.toContain('sort=updatedAt');
  });

  it('MM-1113 ignores unauthorized remembered selections and opens the first visible row', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=completed&limit=50');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'unauthorized-123' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions/unauthorized-123?source=temporal') {
        return Promise.resolve({ ok: false, status: 403, statusText: 'Forbidden' } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=50&stateIn=completed') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{ workflowId: 'visible-456', taskId: 'visible-456', title: 'Visible authorized row' }],
          }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Sidebar list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/visible-456');
    });
    expect(window.location.pathname).not.toBe('/workflows/unauthorized-123');
    expect(readDashboardPreferences().workflowListDisplayMode).toBe('sidebar');
    expect(readDashboardPreferences().lastSelectedWorkflowId).toBe('visible-456');
  });

  it('MM-1113 never navigates to or renders an unauthorized remembered workflow during fallback', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=completed');
    updateDashboardPreferences({ lastSelectedWorkflowId: 'secret-remembered' });
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions/secret-remembered?source=temporal') {
        return Promise.resolve({ ok: false, status: 403, statusText: 'Forbidden' } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=completed') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [{ workflowId: 'authorized-row', taskId: 'authorized-row', title: 'Authorized row' }],
          }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/authorized-row');
    });
    expect(window.location.pathname).not.toBe('/workflows/secret-remembered');
    expect(screen.queryByText(/secret-remembered/i)).toBeNull();
    expect(readDashboardPreferences().lastSelectedWorkflowId).toBe('authorized-row');
  });

  it('MM-1113 selects only returned authorized first-row data', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=running');
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=running') {
        return Promise.resolve({
          ok: true,
          json: async () => ({ items: [{ taskId: 'authorized-task-row', title: 'Authorized task row' }] }),
        } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/authorized-task-row');
    });
    expect(window.location.pathname).not.toContain('unauthorized');
    expect(screen.queryByText(/unauthorized/i)).toBeNull();
  });

  it('MM-1113 exposes a resolving state while the matching workflow list is loading', async () => {
    window.history.replaceState({}, '', '/workflows?limit=25');
    let resolveList: ((response: Response) => void) | undefined;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25') {
        return new Promise<Response>((resolve) => {
          resolveList = resolve;
        });
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    expect((await screen.findByRole('status')).textContent).toContain('Opening first workflow...');
    // The workspace page shows the same resolving state in its detail area.
    expect(screen.getByText('Workflow page status: Opening first workflow...')).toBeTruthy();
    const completeList = resolveList;
    if (!completeList) {
      throw new Error('Expected workflow list request to be pending.');
    }
    completeList({
      ok: true,
      json: async () => ({ items: [{ workflowId: 'first-loading-row' }] }),
    } as Response);
    await waitFor(() => {
      expect(window.location.pathname).toBe('/workflows/first-loading-row');
    });
  });

  it('MM-1113 stays on the table when fallback list resolution fails or has no rows', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=failed') {
        return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(screen.getByRole('status').textContent).toContain('No workflow to open.');
    });
    expect(window.location.pathname).toBe('/workflows');
  });

  it('MM-1113 treats non-object fallback list responses as empty', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=completed');
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=completed') {
        return Promise.resolve({ ok: true, json: async () => null } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(screen.getByRole('status').textContent).toContain('No workflow to open.');
    });
    expect(window.location.pathname).toBe('/workflows');
  });

  it('MM-1113 stays on the table and exposes a recoverable state when fallback list loading fails', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=failed');
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=failed') {
        return Promise.resolve({ ok: false, status: 503, statusText: 'Service Unavailable' } as Response);
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));

    await waitFor(() => {
      expect(screen.getByRole('status').textContent).toContain('Workflow list is unavailable.');
    });
    expect(window.location.pathname).toBe('/workflows');
    expect(window.location.search).toBe('?stateIn=failed');
  });

  it('MM-1113 ignores stale fallback navigation after leaving the workflow surface', async () => {
    window.history.replaceState({}, '', '/workflows?stateIn=running');
    let resolveList: ((response: Response) => void) | undefined;
    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/ui/info') {
        return Promise.resolve({ ok: true, json: async () => uiInfo() } as Response);
      }
      if (url === '/api/executions?source=temporal&pageSize=25&stateIn=running') {
        return new Promise<Response>((resolve) => {
          resolveList = resolve;
        });
      }
      return Promise.resolve({ ok: false, status: 404, statusText: 'Not Found' } as Response);
    });
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'No list' }));
    expect((await screen.findByRole('status')).textContent).toContain('Opening first workflow...');
    fireEvent.click(screen.getByRole('button', { name: 'System' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Providers & Secrets' }));
    expect(await screen.findByText('Worker snapshot: /api/system/worker-pause')).toBeTruthy();

    const completeList = resolveList;
    if (!completeList) {
      throw new Error('Expected workflow list request to be pending.');
    }
    completeList({
      ok: true,
      json: async () => ({ items: [{ workflowId: 'stale-row' }] }),
    } as Response);

    await waitFor(() => {
      expect(window.location.pathname).toBe('/settings/providers-secrets');
    });
    expect(window.location.search).toBe('');
    expect(screen.queryByText(/stale-row/i)).toBeNull();
  });

  it('does not render operational metrics on the workflows home dashboard', async () => {
    window.history.replaceState({}, '', '/workflows');
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Workflow list route loaded')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Workflows' }).getAttribute('href')).toBe('/workflows');
    expect(screen.queryByLabelText('Operational metrics')).toBeNull();
    expect(screen.queryByText('Operational metrics are unavailable.')).toBeNull();
  });

  it('uses the fluid data-wide shell for the skills workspace', async () => {
    window.history.replaceState({}, '', '/skills');
    
    renderWithClient(<DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />);

    expect(await screen.findByText('Skills page loaded')).toBeTruthy();
    expect(document.querySelector('.panel--data-wide')).toBeTruthy();
    expect(document.querySelector('.dashboard-alerts-region')).toBeTruthy();
  });

  it('enforces MM-430 semantic shell class stability for dashboard sources', async () => {
    const { readFileSync } = await import('node:fs');
    const dashboardShellSource = readFileSync(
      `${process.cwd()}/frontend/src/entrypoints/dashboard-app.tsx`,
      'utf8',
    );

    expect(dashboardShellSource).toContain('className="dashboard-root"');
    expect(dashboardShellSource).toContain('className="masthead"');
    expect(dashboardShellSource).toContain('className={`route-nav');
    expect(dashboardShellSource).not.toContain('/proposals');
    expect(dashboardShellSource).not.toContain('Proposals');
  });

  it('renders an explicit error state for unknown pages', async () => {
    window.history.replaceState({}, '', '/not-a-page');
    renderWithClient(
      <DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />,
    );

    expect(await screen.findByText(/Unknown dashboard page:/i)).toBeTruthy();
    expect(screen.getByText('/not-a-page')).toBeTruthy();
  });

  it('treats inherited object keys as unsupported pages', async () => {
    window.history.replaceState({}, '', '/toString');
    renderWithClient(
      <DashboardApp payload={{ page: 'dashboard', apiBase: '/api' }} />,
    );

    expect(await screen.findByText(/Unknown dashboard page:/i)).toBeTruthy();
    expect(screen.getByText('/toString')).toBeTruthy();
  });

  it('renders the OAuth terminal page and attaches through the session bridge', async () => {
    window.history.replaceState({}, '', '/oauth-terminal?session_id=oas_terminal_ui');
    const sentFrames: string[] = [];
    const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const clipboardMock = { writeText: vi.fn() };
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: clipboardMock,
    });
    try {
      class MockWebSocket extends EventTarget {
        static readonly OPEN = 1;
        readonly OPEN = 1;
        readyState = 1;
        onopen: ((event: Event) => void) | null = null;
        onmessage: ((event: MessageEvent) => void) | null = null;
        onclose: ((event: CloseEvent) => void) | null = null;
        onerror: ((event: Event) => void) | null = null;
        constructor(readonly url: string) {
          super();
          setTimeout(() => {
            this.onopen?.(new Event('open'));
            this.onmessage?.(new MessageEvent('message', { data: 'Ready for login' }));
          }, 0);
        }
        send(frame: string) {
          sentFrames.push(frame);
        }
        close() {
          this.onclose?.(new CloseEvent('close'));
        }
      }
      window.WebSocket = MockWebSocket as unknown as typeof WebSocket;
      fetchSpy.mockImplementation((input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/v1/oauth-sessions/oas_terminal_ui') {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              session_id: 'oas_terminal_ui',
              status: 'awaiting_user',
              terminal_session_id: 'term_oas_terminal_ui',
              terminal_bridge_id: 'br_oas_terminal_ui',
            }),
          } as Response);
        }
        if (url === '/api/v1/oauth-sessions/oas_terminal_ui/terminal/attach') {
          return Promise.resolve({
            ok: true,
            json: async () => ({
              session_id: 'oas_terminal_ui',
              terminal_session_id: 'term_oas_terminal_ui',
              terminal_bridge_id: 'br_oas_terminal_ui',
              websocket_url:
                '/api/v1/oauth-sessions/oas_terminal_ui/terminal/ws?token=once',
              attach_token: 'once',
            }),
          } as Response);
        }
        if (url === '/api/v1/secrets') {
          return Promise.resolve({ ok: true, json: async () => ({ items: [] }) } as Response);
        }
        if (url === '/api/v1/provider-profiles') {
          return Promise.resolve({ ok: true, json: async () => [] } as Response);
        }
        return Promise.resolve({
          ok: false,
          status: 404,
          statusText: 'Not Found',
          text: async () => 'Unhandled fetch',
        } as Response);
      });

      renderWithClient(
        <DashboardApp
          payload={{ page: 'dashboard', apiBase: '/api' }}
        />,
      );

      expect(await screen.findByText('Provider Login Terminal', {}, { timeout: 3000 })).toBeTruthy();
      expect(await screen.findByText('Ready for login')).toBeTruthy();
      const terminalElement = screen.getByTestId('oauth-xterm');
      vi.spyOn(terminalElement, 'getBoundingClientRect').mockReturnValue({
        x: 10,
        y: 20,
        left: 10,
        top: 20,
        right: 90,
        bottom: 60,
        width: 80,
        height: 40,
        toJSON: () => ({}),
      } as DOMRect);

      fireEvent.contextMenu(terminalElement, {
        clientX: 24,
        clientY: 32,
      });
      const copyMenuItem = screen.getByRole('menuitem', { name: 'Copy selection' });
      await waitFor(() => {
        expect(document.activeElement).toBe(copyMenuItem);
      });
      fireEvent.contextMenu(document.body, {
        clientX: 200,
        clientY: 220,
      });
      expect(screen.queryByRole('menuitem', { name: 'Copy selection' })).toBeNull();

      fireEvent.contextMenu(terminalElement, {
        clientX: 0,
        clientY: 0,
      });
      const fallbackMenuItem = screen.getByRole('menuitem', { name: 'Copy selection' });
      const fallbackMenu = fallbackMenuItem.closest('.oauth-terminal-context-menu');
      expect(fallbackMenu).toBeInstanceOf(HTMLElement);
      expect((fallbackMenu as HTMLElement).style.left).toBe('34px');
      expect((fallbackMenu as HTMLElement).style.top).toBe('40px');

      fireEvent.click(fallbackMenuItem);
      expect(clipboardMock.writeText).toHaveBeenCalledWith('Ready for login');
      fireEvent.click(screen.getByRole('button', { name: 'Copy selection' }));
      expect(clipboardMock.writeText).toHaveBeenCalledWith('Ready for login');
      await waitFor(() => {
        expect(sentFrames.some((frame) => frame.includes('"heartbeat"'))).toBe(true);
      });
      expect(document.body.textContent).not.toContain('Docker exec');
    } finally {
      if (originalClipboardDescriptor) {
        Object.defineProperty(navigator, 'clipboard', originalClipboardDescriptor);
      } else {
        Reflect.deleteProperty(navigator, 'clipboard');
      }
    }
  });

  it('waits for OAuth terminal readiness before requesting an attach token', async () => {
    window.history.replaceState({}, '', '/oauth-terminal?session_id=oas_terminal_wait');
    const sentFrames: string[] = [];
    const attachCalls: string[] = [];
    const sessionStatuses = [
      { status: 'pending' },
      { status: 'starting' },
      {
        status: 'awaiting_user',
        terminal_session_id: 'term_oas_terminal_wait',
        terminal_bridge_id: 'br_oas_terminal_wait',
      },
    ];

    class MockWebSocket extends EventTarget {
      static readonly OPEN = 1;
      readonly OPEN = 1;
      readyState = 1;
      onopen: ((event: Event) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onclose: ((event: CloseEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      constructor(readonly url: string) {
        super();
        setTimeout(() => {
          this.onopen?.(new Event('open'));
          this.onmessage?.(new MessageEvent('message', { data: 'Ready after wait' }));
        }, 0);
      }
      send(frame: string) {
        sentFrames.push(frame);
      }
      close() {
        this.onclose?.(new CloseEvent('close'));
      }
    }
    window.WebSocket = MockWebSocket as unknown as typeof WebSocket;

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/v1/oauth-sessions/oas_terminal_wait') {
        const nextStatus = sessionStatuses.shift() ?? {
          status: 'awaiting_user',
          terminal_session_id: 'term_oas_terminal_wait',
          terminal_bridge_id: 'br_oas_terminal_wait',
        };
        return Promise.resolve({
          ok: true,
          json: async () => ({
            session_id: 'oas_terminal_wait',
            ...nextStatus,
          }),
        } as Response);
      }
      if (url === '/api/v1/oauth-sessions/oas_terminal_wait/terminal/attach') {
        attachCalls.push(url);
        return Promise.resolve({
          ok: true,
          json: async () => ({
            session_id: 'oas_terminal_wait',
            terminal_session_id: 'term_oas_terminal_wait',
            terminal_bridge_id: 'br_oas_terminal_wait',
            websocket_url: '/api/v1/oauth-sessions/oas_terminal_wait/terminal/ws?token=once',
            attach_token: 'once',
          }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        json: async () => ({ detail: 'Unhandled fetch' }),
      } as Response);
    });

    renderWithClient(
      <DashboardApp
        payload={{ page: 'dashboard', apiBase: '/api' }}
      />,
    );

    expect(await screen.findByText('Provider Login Terminal', {}, { timeout: 3000 })).toBeTruthy();
    await waitFor(() => {
      expect(fetchSpy).toHaveBeenCalledWith(
        '/api/v1/oauth-sessions/oas_terminal_wait',
        expect.objectContaining({ headers: { Accept: 'application/json' } }),
      );
    });
    expect(attachCalls).toEqual([]);

    await waitFor(
      () => {
        expect(attachCalls).toEqual([
          '/api/v1/oauth-sessions/oas_terminal_wait/terminal/attach',
        ]);
      },
      { timeout: 3500 },
    );
    expect(await screen.findByText('Ready after wait')).toBeTruthy();
    expect(sentFrames.some((frame) => frame.includes('"heartbeat"'))).toBe(true);
  });

  it('attaches the OAuth terminal when a Claude session reaches awaiting user', async () => {
    window.history.replaceState({}, '', '/oauth-terminal?session_id=oas_claude_wait');
    const sentFrames: string[] = [];
    const attachCalls: string[] = [];
    const websocketUrls: string[] = [];
    const sessionStatuses = [
      { status: 'starting' },
      {
        status: 'awaiting_user',
        runtime_id: 'claude_code',
        profile_id: 'claude_anthropic',
        terminal_session_id: 'term_oas_claude_wait',
        terminal_bridge_id: 'br_oas_claude_wait',
      },
    ];

    class MockWebSocket extends EventTarget {
      static readonly OPEN = 1;
      readonly OPEN = 1;
      readyState = 1;
      onopen: ((event: Event) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onclose: ((event: CloseEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      constructor(readonly url: string) {
        super();
        websocketUrls.push(url);
        setTimeout(() => {
          this.onopen?.(new Event('open'));
          this.onmessage?.(
            new MessageEvent('message', {
              data: 'Open https://claude.ai/login and paste the returned code',
            }),
          );
        }, 0);
      }
      send(frame: string) {
        sentFrames.push(frame);
      }
      close() {
        this.onclose?.(new CloseEvent('close'));
      }
    }
    window.WebSocket = MockWebSocket as unknown as typeof WebSocket;

    fetchSpy.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/v1/oauth-sessions/oas_claude_wait') {
        const nextStatus = sessionStatuses.shift() ?? {
          status: 'awaiting_user',
          runtime_id: 'claude_code',
          profile_id: 'claude_anthropic',
          terminal_session_id: 'term_oas_claude_wait',
          terminal_bridge_id: 'br_oas_claude_wait',
        };
        return Promise.resolve({
          ok: true,
          json: async () => ({
            session_id: 'oas_claude_wait',
            ...nextStatus,
          }),
        } as Response);
      }
      if (url === '/api/v1/oauth-sessions/oas_claude_wait/terminal/attach') {
        attachCalls.push(url);
        return Promise.resolve({
          ok: true,
          json: async () => ({
            session_id: 'oas_claude_wait',
            terminal_session_id: 'term_oas_claude_wait',
            terminal_bridge_id: 'br_oas_claude_wait',
            websocket_url: '/api/v1/oauth-sessions/oas_claude_wait/terminal/ws?token=once',
            attach_token: 'once',
          }),
        } as Response);
      }
      return Promise.resolve({
        ok: false,
        status: 404,
        statusText: 'Not Found',
        json: async () => ({ detail: 'Unhandled fetch' }),
      } as Response);
    });

    renderWithClient(
      <DashboardApp
        payload={{ page: 'dashboard', apiBase: '/api' }}
      />,
    );

    expect(await screen.findByText('Provider Login Terminal', {}, { timeout: 3000 })).toBeTruthy();
    expect(attachCalls).toEqual([]);

    await waitFor(
      () => {
        expect(attachCalls).toEqual([
          '/api/v1/oauth-sessions/oas_claude_wait/terminal/attach',
        ]);
      },
      { timeout: 3500 },
    );
    expect(websocketUrls).toEqual([
      'ws://localhost:3000/api/v1/oauth-sessions/oas_claude_wait/terminal/ws?token=once',
    ]);
    expect(await screen.findByText(/Open https:\/\/claude\.ai\/login/)).toBeTruthy();
    expect(sentFrames.some((frame) => frame.includes('"heartbeat"'))).toBe(true);
  });
});
