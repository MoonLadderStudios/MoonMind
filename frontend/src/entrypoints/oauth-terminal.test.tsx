import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { OAuthTerminalPage } from './oauth-terminal';
import type { BootPayload } from '../boot/parseBootPayload';

type TerminalDataHandler = (data: string) => void;

const webSocketInstances: MockWebSocket[] = [];

type MockTerminal = {
  cols: number;
  rows: number;
  disposed: boolean;
  dataHandler: TerminalDataHandler | null;
  selection: string;
  loadAddon: ReturnType<typeof vi.fn>;
  open: ReturnType<typeof vi.fn>;
  write: ReturnType<typeof vi.fn>;
  writeln: ReturnType<typeof vi.fn>;
  dispose: ReturnType<typeof vi.fn>;
  reset: ReturnType<typeof vi.fn>;
  getSelection: ReturnType<typeof vi.fn>;
  onData: ReturnType<typeof vi.fn>;
  focus: ReturnType<typeof vi.fn>;
  buffer: { active: { length: number; getLine: (index: number) => { isWrapped: boolean; translateToString: () => string } } };
};

const { terminalInstances } = vi.hoisted(() => ({
  terminalInstances: [] as MockTerminal[],
}));

class MockWebSocket {
  static OPEN = 1;

  readyState = MockWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  send = vi.fn();
  close = vi.fn();

  constructor(public url: string) {
    webSocketInstances.push(this);
  }
}

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80;
    rows = 24;
    disposed = false;
    dataHandler: TerminalDataHandler | null = null;
    selection = '';
    buffer = { active: {
      length: 3,
      getLine: (index: number) => ({
        isWrapped: index === 1,
        translateToString: () => ['https://example.com/auth?', 'code=example', 'One-time code: ABCD'][index]!,
      }),
    } };
    helperTextarea: HTMLTextAreaElement | null = null;

    loadAddon = vi.fn();
    open = vi.fn((element: HTMLElement) => {
      const helperTextarea = document.createElement('textarea');
      helperTextarea.className = 'xterm-helper-textarea';
      element.appendChild(helperTextarea);
      this.helperTextarea = helperTextarea;
    });
    write = vi.fn();
    writeln = vi.fn();
    dispose = vi.fn(() => {
      this.disposed = true;
    });
    reset = vi.fn();
    getSelection = vi.fn(() => this.selection);
    onData = vi.fn((handler: TerminalDataHandler) => {
      this.dataHandler = handler;
      return { dispose: vi.fn() };
    });
    focus = vi.fn(() => {
      this.helperTextarea?.focus();
    });

    constructor() {
      terminalInstances.push(this);
    }
  },
}));

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class {
    fit = vi.fn();
  },
}));

function renderPage() {
  // The session comes from the page URL (see beforeEach), as in production.
  const payload: BootPayload = { page: 'oauth-terminal', apiBase: '/api' };
  render(<OAuthTerminalPage payload={payload} />);
}

function mockAttachFetch() {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: RequestInfo | URL) => {
      const href = String(url);
      if (href.endsWith('/terminal/attach')) {
        return new Response(
          JSON.stringify({
            session_id: 'session-1',
            terminal_session_id: 'terminal-1',
            terminal_bridge_id: 'bridge-1',
            websocket_url: '/ws/oauth/terminal',
            attach_token: 'attach-token',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({
          session_id: 'session-1',
          runtime_id: 'claude_code',
          profile_id: 'claude-anthropic',
          status: 'bridge_ready',
          terminal_session_id: 'terminal-1',
          terminal_bridge_id: 'bridge-1',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }),
  );
}

async function waitForSocket() {
  await waitFor(() => expect(webSocketInstances).toHaveLength(1));
  const socket = webSocketInstances[0];
  if (!socket) {
    throw new Error('Expected OAuth terminal WebSocket');
  }
  act(() => socket.onopen?.());
  return socket;
}

function currentTerminal(): MockTerminal {
  const terminal = terminalInstances[0];
  if (!terminal) {
    throw new Error('Expected OAuth terminal instance');
  }
  return terminal;
}

beforeEach(() => {
  terminalInstances.length = 0;
  webSocketInstances.length = 0;
  mockAttachFetch();
  vi.stubGlobal('WebSocket', MockWebSocket);
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: {
      href: 'http://localhost/oauth-terminal?session_id=session-1',
      origin: 'http://localhost',
      search: '?session_id=session-1',
    },
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('OAuthTerminalPage chrome', () => {
  it('titles the tab and keeps one page h1', async () => {
    renderPage();
    await waitForSocket();
    expect(screen.getByRole('heading', { level: 1, name: 'Provider Login Terminal' })).toBeTruthy();
    expect(document.querySelectorAll('h1')).toHaveLength(1);
    expect(document.title).toBe('Provider Login Terminal | MoonMind');
  });
});

describe('OAuthTerminalPage clipboard behavior', () => {
  it('offers selectable text with intact wrapped URLs without clipboard permission', async () => {
    renderPage();
    await waitForSocket();
    vi.stubGlobal('navigator', {});
    fireEvent.click(screen.getByRole('button', { name: 'Select terminal text' }));
    const output = screen.getByLabelText('Selectable terminal text') as HTMLTextAreaElement;
    expect(output.readOnly).toBe(true);
    expect(output.value).toBe('https://example.com/auth?code=example\nOne-time code: ABCD');
    expect(document.activeElement).toBe(output);
    expect(output.selectionStart).toBe(0);
    expect(output.selectionEnd).toBe(output.value.length);
  });

  it('focuses native paste when clipboard access is unavailable', async () => {
    renderPage();
    await waitForSocket();
    vi.stubGlobal('navigator', {});
    fireEvent.click(screen.getByRole('button', { name: 'Paste from clipboard' }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText('Paste authentication code')));
  });
  it('renders the session projection and finalizes through the shared OAuth endpoint', async () => {
    const storageSetItem = vi.spyOn(window.localStorage.__proto__, 'setItem');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const href = String(url);
        if (href.endsWith('/terminal/attach')) {
          return new Response(
            JSON.stringify({
              session_id: 'session-1',
              terminal_session_id: 'terminal-1',
              terminal_bridge_id: 'bridge-1',
              websocket_url: '/ws/oauth/terminal',
              attach_token: 'attach-token',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (href.endsWith('/finalize')) {
          expect(init?.method).toBe('POST');
          expect(init?.body).toBeUndefined();
          return new Response(
            JSON.stringify({
              session_id: 'session-1',
              runtime_id: 'codex_cli',
              profile_id: 'codex-oauth',
              status: 'succeeded',
              profile_summary: {
                profile_id: 'codex-oauth',
                runtime_id: 'codex_cli',
                provider_id: 'openai',
                provider_label: 'OpenAI',
                credential_source: 'oauth_volume',
                runtime_materialization_mode: 'oauth_home',
                account_label: 'Codex Team',
                enabled: true,
                is_default: false,
                rate_limit_policy: 'backoff',
              },
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            session_id: 'session-1',
            runtime_id: 'codex_cli',
            profile_id: 'codex-oauth',
            status: 'awaiting_user',
            expires_at: '2026-05-05T22:00:00Z',
            terminal_session_id: 'terminal-1',
            terminal_bridge_id: 'bridge-1',
            session_transport: 'moonmind_pty_ws',
            profile_summary: {
              profile_id: 'codex-oauth',
              runtime_id: 'codex_cli',
              provider_id: 'openai',
              provider_label: 'OpenAI',
              credential_source: 'oauth_volume',
              runtime_materialization_mode: 'oauth_home',
              account_label: 'Codex Team',
              enabled: false,
              is_default: false,
              rate_limit_policy: 'backoff',
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    renderPage();
    await waitForSocket();

    fireEvent.click(await screen.findByRole('button', { name: 'Finalize' }));

    expect((await screen.findAllByText('Succeeded')).length).toBeGreaterThan(0);
    expect(await screen.findByText('Provider profile connected')).toBeTruthy();
    expect(storageSetItem).toHaveBeenCalledWith(
      'moonmind:provider-profile-updated',
      expect.stringContaining('codex-oauth'),
    );
  });

  it('reports registration progress after finalize until MoonMind confirms the profile', async () => {
    const storageSetItem = vi.spyOn(window.localStorage.__proto__, 'setItem');
    const profileSummary = {
      profile_id: 'claude-anthropic',
      runtime_id: 'claude_code',
      provider_id: 'anthropic',
      provider_label: 'Anthropic',
      credential_source: 'oauth_volume',
      runtime_materialization_mode: 'oauth_home',
      account_label: 'Claude Team',
      enabled: true,
      is_default: false,
      rate_limit_policy: 'backoff',
    };
    let finalized = false;
    let sessionReadsAfterFinalize = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL) => {
        const href = String(url);
        if (href.endsWith('/terminal/attach')) {
          return new Response(
            JSON.stringify({
              session_id: 'session-1',
              terminal_session_id: 'terminal-1',
              terminal_bridge_id: 'bridge-1',
              websocket_url: '/ws/oauth/terminal',
              attach_token: 'attach-token',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (href.endsWith('/finalize')) {
          finalized = true;
          // The API saves the profile, then hands host validation to the
          // OAuth workflow, which owns the transition to succeeded.
          return new Response(
            JSON.stringify({
              session_id: 'session-1',
              runtime_id: 'claude_code',
              profile_id: 'claude-anthropic',
              status: 'registering_profile',
              profile_summary: profileSummary,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (finalized) {
          sessionReadsAfterFinalize += 1;
        }
        return new Response(
          JSON.stringify({
            session_id: 'session-1',
            runtime_id: 'claude_code',
            profile_id: 'claude-anthropic',
            status: finalized ? 'succeeded' : 'awaiting_user',
            terminal_session_id: 'terminal-1',
            terminal_bridge_id: 'bridge-1',
            profile_summary: profileSummary,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    renderPage();
    await waitForSocket();

    fireEvent.click(await screen.findByRole('button', { name: 'Finalize' }));

    const progress = await screen.findByText('Registering provider profile…');
    expect(progress.closest('[role="status"]')).toBeTruthy();
    // A confirmed request is not re-offered while MoonMind finishes it.
    expect(screen.queryByRole('button', { name: 'Finalize' })).toBeNull();
    expect(screen.queryByText('Provider profile connected')).toBeNull();

    const success = await screen.findByText('Provider profile connected', {}, { timeout: 4000 });
    const successRegion = success.closest('[role="status"]');
    expect(successRegion?.textContent).toContain('claude-anthropic');
    expect(successRegion?.textContent).toContain('Claude Team');
    expect(
      screen.getByRole('link', { name: 'Return to Providers & Secrets' }).getAttribute('href'),
    ).toBe('/settings/providers-secrets');
    expect(screen.queryByText('Registering provider profile…')).toBeNull();
    expect(sessionReadsAfterFinalize).toBeGreaterThan(0);
    expect(storageSetItem).toHaveBeenCalledWith(
      'moonmind:provider-profile-updated',
      expect.stringContaining('claude-anthropic'),
    );
  });

  it('supports native paste and Enter submission for Codex OAuth sessions', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL) => {
        const href = String(url);
        if (href.endsWith('/terminal/attach')) {
          return new Response(
            JSON.stringify({
              session_id: 'session-1',
              terminal_session_id: 'terminal-1',
              terminal_bridge_id: 'bridge-1',
              websocket_url: '/ws/oauth/terminal',
              attach_token: 'attach-token',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            session_id: 'session-1',
            runtime_id: 'codex_cli',
            profile_id: 'codex-oauth',
            status: 'bridge_ready',
            terminal_session_id: 'terminal-1',
            terminal_bridge_id: 'bridge-1',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    renderPage();
    const socket = await waitForSocket();
    fireEvent.change(screen.getByLabelText('Paste authentication code'), {
      target: { value: 'example-code' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send to terminal' }));
    expect(socket.send).toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: 'example-code\r' }),
    );
  });

  it('shows the recovery action only for recoverable terminal sessions', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            session_id: 'session-1',
            runtime_id: 'codex_cli',
            profile_id: 'codex-oauth',
            status: 'failed',
            failure_reason:
              '"token": "json-secret", password: plain-secret, api_key=key-secret in /home/app/.codex/auth.json',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    );

    renderPage();

    expect(
      await screen.findByText(
        '"token": "[REDACTED]", password: [REDACTED], api_key=[REDACTED] in [REDACTED_AUTH_PATH]',
      ),
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Reconnect' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Finalize' })).toBeNull();
  });

  it('navigates to the replacement session returned by reconnect', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const href = String(url);
        if (href.endsWith('/reconnect')) {
          expect(init?.method).toBe('POST');
          return new Response(
            JSON.stringify({
              session_id: 'session-2',
              runtime_id: 'codex_cli',
              profile_id: 'codex-oauth',
              status: 'bridge_ready',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            session_id: 'session-1',
            runtime_id: 'codex_cli',
            profile_id: 'codex-oauth',
            status: 'failed',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }),
    );

    renderPage();

    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect' }));

    await waitFor(() => {
      expect(window.location.href).toBe(
        'http://localhost/oauth-terminal?session_id=session-2',
      );
    });
  });

  it('forwards browser paste events from the xterm helper textarea to the terminal bridge once', async () => {
    renderPage();
    const socket = await waitForSocket();
    const terminalSurface = document.querySelector('.oauth-terminal-xterm') as HTMLElement;
    const helperTextarea = terminalSurface.querySelector('textarea') as HTMLTextAreaElement;
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    const inputFrame = JSON.stringify({ type: 'input', data: 'oauth-code-123' });
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: {
        getData: vi.fn(() => 'oauth-code-123'),
      },
    });

    helperTextarea.dispatchEvent(pasteEvent);

    expect(pasteEvent.defaultPrevented).toBe(true);
    expect(socket.send).toHaveBeenCalledWith(inputFrame);
    expect(socket.send.mock.calls.filter(([payload]) => payload === inputFrame)).toHaveLength(1);
  });

  it('leaves Ctrl+V available for the browser paste event', async () => {
    renderPage();
    await waitForSocket();
    const event = new KeyboardEvent('keydown', {
      key: 'v',
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    const terminalSurface = document.querySelector('.oauth-terminal-xterm') as HTMLElement;

    terminalSurface.dispatchEvent(event);

    expect(event.defaultPrevented).toBe(false);
  });

  it('copies selected terminal text with Ctrl+C instead of sending interrupt', async () => {
    renderPage();
    const socket = await waitForSocket();
    const terminal = currentTerminal();
    terminal.selection = 'selected text';
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal('navigator', {
      clipboard: {
        writeText,
      },
    });
    const terminalSurface = document.querySelector('.oauth-terminal-xterm') as HTMLElement;

    fireEvent.keyDown(terminalSurface, { key: 'c', ctrlKey: true });

    expect(writeText).toHaveBeenCalledWith('selected text');
    expect(socket.send).not.toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: '\u0003' }),
    );
  });

  it('leaves Ctrl+C available for terminal input when no text is selected', async () => {
    renderPage();
    await waitForSocket();
    const terminal = currentTerminal();
    const event = new KeyboardEvent('keydown', {
      key: 'c',
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    const terminalSurface = document.querySelector('.oauth-terminal-xterm') as HTMLElement;

    terminalSurface.dispatchEvent(event);
    terminal.dataHandler?.('\u0003');

    expect(event.defaultPrevented).toBe(false);
  });

  it('loads clipboard text into the paste box from the toolbar button', async () => {
    renderPage();
    await waitForSocket();
    vi.stubGlobal('navigator', {
      clipboard: {
        readText: vi.fn(async () => 'button-paste'),
      },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Paste from clipboard' }));

    await waitFor(() => {
      expect(
        (screen.getByLabelText('Paste authentication code') as HTMLTextAreaElement).value,
      ).toBe('button-paste');
    });
  });

  it.each(['', '\n', '\r\n'])('submits a Claude code with Enter (copied suffix %j)', async (suffix) => {
    renderPage();
    const socket = await waitForSocket();

    fireEvent.change(screen.getByLabelText('Paste authentication code'), {
      target: { value: `manual-auth-code${suffix}` },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send to terminal' }));

    expect(socket.send).toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: 'manual-auth-code\r' }),
    );
    expect(
      (screen.getByLabelText('Paste authentication code') as HTMLTextAreaElement).value,
    ).toBe('');
  });

  it('focuses the xterm instance when the terminal surface is clicked', async () => {
    renderPage();
    await waitForSocket();
    const terminal = currentTerminal();
    const terminalSurface = document.querySelector('.oauth-terminal-xterm') as HTMLElement;

    fireEvent.click(terminalSurface);

    expect(terminal.focus).toHaveBeenCalledTimes(1);
  });

  it('reattaches to the running login when a backgrounded phone drops the socket', async () => {
    renderPage();
    const firstSocket = await waitForSocket();
    const terminal = currentTerminal();

    // Mobile browsers close the socket while the operator signs in on another tab.
    act(() => firstSocket.onclose?.(new CloseEvent('close', { code: 1006 })));
    expect(await screen.findByText('Reconnecting terminal')).toBeTruthy();

    await waitFor(() => expect(webSocketInstances).toHaveLength(2), { timeout: 3000 });
    const secondSocket = webSocketInstances[1]!;
    act(() => secondSocket.onopen?.());

    // The server replays the login output, so the old copy is cleared first.
    expect(terminal.reset).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Connected')).toBeTruthy();
    const attachCalls = vi
      .mocked(fetch)
      .mock.calls.filter(([url]) => String(url).endsWith('/terminal/attach'));
    expect(attachCalls).toHaveLength(2);

    fireEvent.change(screen.getByLabelText('Paste authentication code'), {
      target: { value: 'code#state' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send to terminal' }));
    expect(secondSocket.send).toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: 'code#state\r' }),
    );
    expect(firstSocket.send).not.toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: 'code#state\r' }),
    );
  });

  it('reattaches immediately when the operator returns to the tab', async () => {
    renderPage();
    const firstSocket = await waitForSocket();
    act(() => firstSocket.onclose?.(new CloseEvent('close', { code: 1006 })));

    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    await waitFor(() => expect(webSocketInstances).toHaveLength(2), { timeout: 500 });
  });

  it('does not reattach after the server ends the terminal', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPage();
      const socket = await waitForSocket();
      act(() => socket.onclose?.(new CloseEvent('close', { code: 1011 })));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20000);
      });
      expect(webSocketInstances).toHaveLength(1);
      expect(screen.getByText('Closed')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not retry a terminal that never connected', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPage();
      await waitFor(() => expect(webSocketInstances).toHaveLength(1));
      // Browsers report a rejected WebSocket handshake as an abnormal close.
      act(() => webSocketInstances[0]!.onclose?.(new CloseEvent('close', { code: 1006 })));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20000);
      });
      expect(webSocketInstances).toHaveLength(1);
      expect(screen.getByText('Closed')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps reattaching while the server still holds the dropped connection', async () => {
    const respond = vi.mocked(fetch).getMockImplementation()!;
    let attachCount = 0;
    vi.mocked(fetch).mockImplementation(async (url, init) => {
      if (String(url).endsWith('/terminal/attach') && ++attachCount === 2) {
        return new Response(JSON.stringify({ detail: 'Terminal already attached.' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return respond(url, init);
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPage();
      const socket = await waitForSocket();
      act(() => socket.onclose?.(new CloseEvent('close', { code: 1006 })));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(attachCount).toBe(3);
      expect(webSocketInstances).toHaveLength(2);
      expect(screen.getByText('Reconnecting terminal')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows why the first terminal attach was refused', async () => {
    const respond = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (url, init) => {
      if (String(url).endsWith('/terminal/attach')) {
        return new Response(JSON.stringify({ detail: 'Terminal already attached.' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return respond(url, init);
    });
    renderPage();
    expect(await screen.findByText('Terminal already attached.')).toBeTruthy();
    expect(webSocketInstances).toHaveLength(0);
  });

  it('keeps the manually pasted authentication code when the terminal socket is not open', async () => {
    renderPage();
    const socket = await waitForSocket();
    socket.readyState = 0;

    fireEvent.change(screen.getByLabelText('Paste authentication code'), {
      target: { value: 'manual-auth-code' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send to terminal' }));

    expect(socket.send).not.toHaveBeenCalledWith(
      JSON.stringify({ type: 'input', data: 'manual-auth-code\r' }),
    );
    expect(
      (screen.getByLabelText('Paste authentication code') as HTMLTextAreaElement).value,
    ).toBe('manual-auth-code');
    expect(screen.getByRole('alert').textContent).toContain('Your code has been kept');
  });
});
