import { FormEvent, useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useSearchParams } from 'react-router-dom';

import type { components } from '../../generated/openapi';
import { Button } from '../Button';
import { ApiError, fetchApiResponse } from '../../lib/api/client';
import { GithubTokenProbePanel } from './GithubTokenProbePanel';
import { useSettingsDraftGuard, useSettingsDraftRegistration } from './SettingsDraftGuard';

type Connection = components['schemas']['RepositoryConnectionView'];
type ConnectionList = components['schemas']['RepositoryConnectionListResponse'];
type AppBeginResponse = components['schemas']['GitHubAppBeginResponse'];
type UpdateBody = Omit<components['schemas']['ConnectionUpdateRequest'], 'token'>;

interface PendingUpdate {
  name: string;
  githubOwner: string;
  permissions: PermissionEdits;
  tokenFingerprint: string | null;
  body: UpdateBody;
}

interface Notice {
  level: 'ok' | 'error';
  text: string;
}

export const SOURCE_CONTROL_QUERY_KEY = ['repository-connections'] as const;
const API = '/api/v1/repository-connections';
const PENDING_APP_KEY = 'moonmind.sourceControl.pendingApp';
// Grants recorded before publishing included issues still publish.
const REQUIRED_PUBLISH_OPERATIONS = ['read', 'write', 'branch_write', 'review_request'];
const DEFAULT_GITHUB_OPERATIONS = ['read', 'merge_request'];
const PERMISSION_CHOICES = [
  {
    key: 'publish',
    label: 'Allow publishing (push branches, open pull requests and update issues)',
    operations: [...REQUIRED_PUBLISH_OPERATIONS, 'issues'],
  },
  { key: 'merge_request', label: 'Allow merging pull requests', operations: ['merge_request'] },
  { key: 'projects', label: 'Allow project board updates', operations: ['projects'] },
  { key: 'actions_dispatch', label: 'Allow GitHub Actions workflow dispatch (Actions write)', operations: ['actions_dispatch'] },
] as const;
type PermissionEdits = Partial<Record<(typeof PERMISSION_CHOICES)[number]['key'], boolean>>;
// Settings drafts owned by the detail pane; switching panes replaces only these.
const DRAFT_IDS = {
  pat: 'source-control-pat',
  app: 'source-control-app',
  edit: (connectionId: string) => `source-control-edit:${connectionId}`,
  assignment: (connectionId: string) => `source-control-assignment:${connectionId}`,
};

export interface SourceControlConnectionsProps {
  canRunProbe: boolean;
  onNotice?: (notice: Notice | null) => void;
  /** Leaves the page for the GitHub App install screen. */
  navigate?: (url: string) => void;
}

/** A save whose outcome is unknown: the request may have committed. */
class UncertainSaveError extends Error {}

function newRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

export function connectionIdFor(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 63)
    .replace(/-+$/g, '');
  return slug || 'github';
}

async function sendJson<T>(url: string, method: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetchApiResponse(
      url,
      {
        method,
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      },
      ({ detail, status }) => (typeof detail === 'string' ? detail : `HTTP ${status}`),
    );
  } catch (error) {
    // A network failure or a 5xx other than 503 may have committed the save.
    if (!(error instanceof ApiError) || (error.status >= 500 && error.status !== 503)) {
      throw new UncertainSaveError('The save could not be confirmed.');
    }
    throw error;
  }
  return (await response.json().catch(() => ({}))) as T;
}

async function fetchConnection(id: string): Promise<Connection | null> {
  let response: Response;
  try {
    response = await fetchApiResponse(
      `${API}/${encodeURIComponent(id)}`,
      { headers: { Accept: 'application/json' } },
      ({ status }) => `Could not reload the connection (HTTP ${status}).`,
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
  return (await response.json()) as Connection;
}

async function updateCommitted(id: string, requestId: string): Promise<boolean> {
  const response = await fetchApiResponse(
    `${API}/${encodeURIComponent(id)}/requests/${encodeURIComponent(requestId)}`,
    { headers: { Accept: 'application/json' } },
    () => 'The change could not be confirmed.',
  );
  const status = (await response.json()) as components['schemas']['ConnectionRequestStatus'];
  return status.committed === true;
}

async function tokenFingerprint(token: string): Promise<string | null> {
  if (!token) return '';
  // Retain only an in-memory digest to recognize the same secret on re-entry.
  // HTTP deployments may lack WebCrypto; never assume two tokens match there.
  if (!globalThis.crypto?.subtle) return null;
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(token));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function kindLabel(connection: Connection): string {
  switch (connection.credentialKind) {
    case 'personal_access_token':
      return 'Personal access token';
    case 'github_app':
      return 'GitHub App installation';
    case 'deployment':
      return 'Deployment GitHub credential';
    default:
      return 'Other credential';
  }
}

function assignmentSummary(connection: Connection): string {
  const count = connection.assignments?.length ?? 0;
  if (count === 0) return 'No repositories assigned';
  return count === 1 ? '1 repository' : `${count} repositories`;
}

function canPublish(operations: readonly string[]): boolean {
  return REQUIRED_PUBLISH_OPERATIONS.every((operation) => operations.includes(operation));
}

function permissionSummary(connection: Connection): string {
  const operations = connection.allowedOperations;
  const labels = [canPublish(operations) ? 'read and publish' : 'read'];
  if (connection.hostingService === 'github' && operations.includes('merge_request')) {
    labels.push('merge pull requests');
  }
  if (operations.includes('projects')) labels.push('project boards');
  if (operations.includes('actions_dispatch')) labels.push('Actions dispatch');
  return labels.length === 1 && labels[0] === 'read' ? 'read only' : labels.join(', ');
}

// Apply only the controls the operator changed. Rebuilding all grants from
// checkboxes would overwrite older or more narrowly scoped publishing grants.
function editedOperations(current: readonly string[], edits: PermissionEdits): string[] {
  const operations = new Set(current);
  for (const choice of PERMISSION_CHOICES) {
    const allowed = edits[choice.key];
    if (allowed === undefined) continue;
    for (const operation of choice.operations) {
      if (allowed) operations.add(operation);
      else if (operation !== 'read') operations.delete(operation);
    }
  }
  return [...operations];
}

function PermissionFields({ current, edits, onChange, showMerge, disabled }: {
  current: readonly string[];
  edits: PermissionEdits;
  onChange: (edits: PermissionEdits) => void;
  showMerge: boolean;
  disabled: boolean;
}) {
  return PERMISSION_CHOICES.map(({ key, label }) => {
    if ((key === 'merge_request' || key === 'actions_dispatch') && !showMerge) return null;
    const saved = key === 'publish' ? canPublish(current) : current.includes(key);
    return (
      <label key={key} className="flex items-center gap-2 text-sm text-slate-700 dark:text-slate-200">
        <input
          type="checkbox"
          checked={edits[key] ?? saved}
          disabled={disabled}
          onChange={(event) => {
            const next = { ...edits };
            if (event.target.checked === saved) delete next[key];
            else next[key] = event.target.checked;
            onChange(next);
          }}
        />
        {label}
      </label>
    );
  });
}

// Repository names shown on a collapsed row before the rest are counted.
const ROW_REPOSITORY_LIMIT = 4;

const inputClass =
  'w-full min-w-0 rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 shadow-sm focus:outline-hidden focus:ring-2 focus:ring-mm-accent dark:border-slate-700 dark:bg-slate-900 dark:text-white';

function GithubOwnerField({ value, onChange, disabled }: {
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
}) {
  return (
    <label className="flex flex-col gap-1 text-sm">
      <span className="font-medium text-slate-700 dark:text-slate-200">GitHub organization or user (optional)</span>
      <input
        className={inputClass}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled}
        maxLength={39}
        pattern={String.raw`[A-Za-z0-9]([A-Za-z0-9_\-]*[A-Za-z0-9])?`}
        title="Enter a GitHub account name, such as octocat."
        autoComplete="off"
        autoCapitalize="none"
        spellCheck={false}
        placeholder="octocat"
      />
      <span className="text-xs text-slate-500 dark:text-slate-400">
        Use this token for repositories owned by this GitHub account.
      </span>
    </label>
  );
}

function ErrorText({ children }: { children: string | null }) {
  if (!children) return null;
  return (
    <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">
      {children}
    </p>
  );
}

export function SourceControlConnections({
  canRunProbe,
  onNotice,
  navigate = (url) => window.location.assign(url),
}: SourceControlConnectionsProps) {
  const queryClient = useQueryClient();
  const { requestDeparture } = useSettingsDraftGuard();
  const [searchParams, setSearchParams] = useSearchParams();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [adding, setAdding] = useState<'pat' | 'app' | null>(null);
  // Stable request identities per operation, reused only to retry the same
  // uncertain operation and cleared once its outcome is known.
  const requestIds = useRef(new Map<string, string>());
  const selectedRef = useRef<string | null>(null);
  selectedRef.current = selectedId;

  const connectionsQuery = useQuery<ConnectionList>({
    queryKey: SOURCE_CONTROL_QUERY_KEY,
    queryFn: async () => {
      const response = await fetchApiResponse(
        API,
        { headers: { Accept: 'application/json' } },
        'Failed to load connections',
      );
      return response.json();
    },
  });
  const connections = connectionsQuery.data?.items ?? [];
  const selected = connections.find((item) => item.id === selectedId);

  /**
   * Replace the detail pane only after its own drafts are clean or discarded;
   * drafts elsewhere on the page are not affected.
   */
  function showPane(next: { adding: 'pat' | 'app' | null; selectedId: string | null }) {
    const paneDraftIds =
      adding === 'pat'
        ? [DRAFT_IDS.pat]
        : adding === 'app'
          ? [DRAFT_IDS.app]
          : selected
            ? [DRAFT_IDS.edit(selected.id), DRAFT_IDS.assignment(selected.id)]
            : [];
    const unchanged =
      next.adding === adding && (next.adding !== null || next.selectedId === (selected?.id ?? null));
    if (unchanged) return;
    requestDeparture(
      () => {
        setAdding(next.adding);
        setSelectedId(next.selectedId);
      },
      'Switch connections? Your unsaved Source Control draft will be discarded.',
      paneDraftIds,
    );
  }

  function requestIdFor(operation: string): string {
    const existing = requestIds.current.get(operation);
    if (existing) return existing;
    const created = newRequestId();
    requestIds.current.set(operation, created);
    return created;
  }

  function settle(operation: string) {
    requestIds.current.delete(operation);
  }

  /** Show the committed server record before anything else is offered. */
  function showCommitted(connection: Connection) {
    queryClient.setQueryData<ConnectionList>(SOURCE_CONTROL_QUERY_KEY, (current) => {
      const recorded = current?.items.find((item) => item.id === connection.id);
      // Responses can arrive out of order across save, assignment and disable.
      // A confirmed newer policy must never be replaced by an older projection.
      if (recorded && recorded.policyRevision > connection.policyRevision) return current;
      const items = (current?.items ?? []).filter((item) => item.id !== connection.id);
      return {
        items: [...items, connection].sort((a, b) => a.displayName.localeCompare(b.displayName)),
      };
    });
    void queryClient.invalidateQueries({ queryKey: SOURCE_CONTROL_QUERY_KEY });
  }

  // GitHub returns here after an App installation with its installation ID.
  const callbackStarted = useRef(false);
  const [appCallbackError, setAppCallbackError] = useState<string | null>(null);
  useEffect(() => {
    const installationId = searchParams.get('installation_id');
    const state = searchParams.get('state');
    if (!installationId || !state || callbackStarted.current) return;
    callbackStarted.current = true;
    let pending: { connectionId?: string; state?: string };
    try {
      pending = JSON.parse(window.sessionStorage.getItem(PENDING_APP_KEY) ?? '{}');
    } catch {
      pending = {};
    }
    const clearParams = () =>
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          ['installation_id', 'state', 'setup_action', 'code'].forEach((key) => next.delete(key));
          return next;
        },
        { replace: true },
      );
    if (!pending.connectionId || pending.state !== state) {
      setAppCallbackError('This GitHub App installation was not started here. Start the App connection again.');
      clearParams();
      return;
    }
    const connectionId = pending.connectionId;
    void (async () => {
      try {
        await sendJson(`${API}/github-app/callback`, 'POST', { state, installationId, connectionId });
        window.sessionStorage.removeItem(PENDING_APP_KEY);
        const saved = await fetchConnection(connectionId);
        if (saved) showCommitted(saved);
        setSelectedId(connectionId);
        onNotice?.({ level: 'ok', text: 'GitHub App connection saved.' });
      } catch (err) {
        setAppCallbackError(err instanceof Error ? err.message : 'GitHub App connection failed.');
      } finally {
        clearParams();
      }
    })();
  }, [searchParams]);

  return (
    <section
      aria-label="Source Control"
      className="rounded-3xl border border-mm-border/80 bg-transparent p-6 shadow-sm"
    >
      <header className="flex flex-wrap items-start justify-between gap-3 pb-3">
        <div className="min-w-0 space-y-1">
          <h3 className="m-0 text-lg font-semibold text-slate-900 dark:text-white">Source Control</h3>
          <p className="m-0 max-w-2xl text-sm text-slate-600 dark:text-slate-400">
            Connect GitHub tokens to an organization or user, or assign individual repositories.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            className="text-sm"
            onClick={() => showPane({ adding: 'pat', selectedId: null })}
          >
            Add token connection
          </Button>
          <Button
            variant="secondary"
            className="text-sm"
            onClick={() => showPane({ adding: 'app', selectedId: null })}
          >
            Connect GitHub App
          </Button>
        </div>
      </header>

      <ErrorText>{appCallbackError}</ErrorText>

      {adding ? (
        <div className="source-control-panel">
          {adding === 'pat' ? (
            <PatCreateForm
              requestIdFor={requestIdFor}
              settle={settle}
              onCommitted={(connection) => {
                showCommitted(connection);
                setAdding(null);
                setSelectedId(connection.id);
                onNotice?.({ level: 'ok', text: `Saved ${connection.displayName}.` });
              }}
              onCancel={() => setAdding(null)}
            />
          ) : (
            <AppConnectForm requestIdFor={requestIdFor} navigate={navigate} onCancel={() => setAdding(null)} />
          )}
        </div>
      ) : null}

      {/* A failed refresh is reported beside the rows already loaded: replacing
          them would unmount an open connection and drop its unsaved drafts. */}
      {connectionsQuery.isError ? (
        <p role="alert" className="text-sm text-rose-700 dark:text-rose-300">
          Failed to load connections. Saved connections are unchanged.
        </p>
      ) : null}
      {connectionsQuery.isLoading ? (
        <p className="text-sm text-slate-500">Loading connections…</p>
      ) : connections.length === 0 ? (
        connectionsQuery.isError ? null : (
          <p className="text-sm text-slate-600 dark:text-slate-400">
            No connections yet. Add a token connection or connect a GitHub App.
          </p>
        )
      ) : (
        <ul aria-label="Connections" className="source-control-list">
          {connections.map((connection) => {
            const isSelected = selected?.id === connection.id;
            const assignments = connection.assignments ?? [];
            const detailId = `source-control-connection-${connection.id}`;
            return (
              <li key={connection.id}>
                <div className="source-control-row">
                  <div className="source-control-row-identity">
                    <h4 className="m-0 text-sm font-medium text-slate-900 dark:text-white [overflow-wrap:anywhere]">
                      <button
                        type="button"
                        aria-current={isSelected ? 'true' : undefined}
                        aria-expanded={isSelected}
                        aria-controls={isSelected ? detailId : undefined}
                        onClick={() => showPane({ adding: null, selectedId: isSelected ? null : connection.id })}
                        className="source-control-row-toggle"
                      >
                        <svg aria-hidden="true" className="shrink-0" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" focusable="false">
                          <path d={isSelected ? 'M4 6l4 4 4-4' : 'M6 4l4 4-4 4'} />
                        </svg>
                        {connection.displayName}
                      </button>
                    </h4>
                    <p className="m-0 pl-5 text-xs text-slate-600 dark:text-slate-400">
                      {kindLabel(connection)} · {permissionSummary(connection)}
                      {connection.lifecycle !== 'active' ? ' · Disabled' : ''}
                    </p>
                  </div>
                  <div className="source-control-row-repositories">
                    {connection.githubOwner ? (
                      <span className="source-control-chip">{connection.githubOwner}/*</span>
                    ) : null}
                    {assignments.length === 0 && !connection.githubOwner ? (
                      <span className="text-xs text-amber-700 dark:text-amber-300">No repositories assigned</span>
                    ) : null}
                    {assignments.length > 0 && isSelected ? (
                      // The open panel lists and manages them; the row keeps the count.
                      <span className="text-xs text-slate-600 dark:text-slate-400">{assignmentSummary(connection)}</span>
                    ) : null}
                    {!isSelected ? (
                      <>
                        {assignments.slice(0, ROW_REPOSITORY_LIMIT).map((assignment) => (
                          <span key={assignment.providerRepoId ?? assignment.repository} className="source-control-chip">
                            {assignment.repository}
                          </span>
                        ))}
                        {assignments.length > ROW_REPOSITORY_LIMIT ? (
                          <span className="text-xs text-slate-500 dark:text-slate-400">
                            +{assignments.length - ROW_REPOSITORY_LIMIT} more
                          </span>
                        ) : null}
                      </>
                    ) : null}
                  </div>
                </div>
                {isSelected ? (
                  <div id={detailId} className="source-control-panel">
                    <ConnectionDetail
                      key={connection.id}
                      connection={connection}
                      canRunProbe={canRunProbe}
                      onNotice={onNotice}
                      requestIdFor={requestIdFor}
                      settle={settle}
                      isStillSelected={(id) => selectedRef.current === id}
                      onCommitted={showCommitted}
                      onReload={() => queryClient.invalidateQueries({ queryKey: SOURCE_CONTROL_QUERY_KEY })}
                    />
                  </div>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

function PatCreateForm({
  requestIdFor,
  settle,
  onCommitted,
  onCancel,
}: {
  requestIdFor: (operation: string) => string;
  settle: (operation: string) => void;
  onCommitted: (connection: Connection) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState('');
  const [githubOwner, setGithubOwner] = useState('');
  const [token, setToken] = useState('');
  const [permissions, setPermissions] = useState<PermissionEdits>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function discard() {
    settle(`create:${connectionIdFor(name)}`);
    setName('');
    setGithubOwner('');
    setToken('');
    setPermissions({});
    setError(null);
  }

  useSettingsDraftRegistration(DRAFT_IDS.pat, Boolean(name || githubOwner || token || Object.keys(permissions).length || saving), discard);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const connectionId = connectionIdFor(name);
    const operation = `create:${connectionId}`;
    const transient = token;
    // The token leaves component state as soon as it is handed to the request.
    setToken('');
    setSaving(true);
    setError(null);
    try {
      const saved = await sendJson<Connection>(`${API}/pat`, 'POST', {
        requestId: requestIdFor(operation),
        connectionId,
        displayName: name.trim(),
        ...(githubOwner.trim() ? { githubOwner: githubOwner.trim() } : {}),
        token: transient,
        allowedOperations: editedOperations(DEFAULT_GITHUB_OPERATIONS, permissions),
      });
      settle(operation);
      onCommitted(saved);
    } catch (err) {
      if (err instanceof UncertainSaveError) {
        // Reconcile the same operation instead of resubmitting the POST.
        const committed = await fetchConnection(connectionId).catch(() => null);
        if (committed) {
          settle(operation);
          onCommitted(committed);
          return;
        }
        setError('The connection was not saved. Enter the token again to retry the same request.');
      } else if (err instanceof ApiError) {
        settle(operation);
        setError(
          err.status === 409 && err.message.includes('connection id already exists')
            ? `A connection with the ID "${connectionId}" already exists. Choose another name.`
            : err.status === 401
              ? 'Your session ended. Sign in again, then re-enter the token.'
              : err.message,
        );
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <form aria-label="Add token connection" className="space-y-3" onSubmit={submit}>
      <h4 className="text-base font-semibold text-slate-900 dark:text-white">Add token connection</h4>
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium text-slate-700 dark:text-slate-200">Connection name</span>
        <input className={inputClass} value={name} onChange={(e) => setName(e.target.value)} required autoComplete="off" />
      </label>
      <GithubOwnerField value={githubOwner} onChange={setGithubOwner} disabled={saving} />
      <div className="flex flex-col gap-1 text-sm">
        <label className="flex flex-col gap-1">
          <span className="font-medium text-slate-700 dark:text-slate-200">GitHub personal access token</span>
          <input
            className={inputClass}
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            required
            autoComplete="off"
            spellCheck={false}
            aria-describedby="source-control-token-help"
          />
        </label>
        <span id="source-control-token-help" className="text-xs text-slate-500 dark:text-slate-400">
          Stored encrypted as a Managed Secret. It is never shown again.
        </span>
      </div>
      <PermissionFields
        current={DEFAULT_GITHUB_OPERATIONS}
        edits={permissions}
        onChange={setPermissions}
        showMerge
        disabled={saving}
      />
      <ErrorText>{error}</ErrorText>
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" type="submit" disabled={saving || !name.trim() || !token}>
          {saving ? 'Saving…' : 'Save connection'}
        </Button>
        <Button variant="ghost"
          onClick={() => {
            discard();
            onCancel();
          }}
        >
          Cancel
        </Button>
      </div>
    </form>
  );
}

function AppConnectForm({
  requestIdFor,
  navigate,
  onCancel,
}: {
  requestIdFor: (operation: string) => string;
  navigate: (url: string) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState('');
  const [appSlug, setAppSlug] = useState('');
  const [appId, setAppId] = useState('');
  const [repositories, setRepositories] = useState('');
  const [permissions, setPermissions] = useState<PermissionEdits>({});
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [setupUrl, setSetupUrl] = useState<string | null>(null);
  const requestedRepositories = Array.from(new Set(repositories.split(/[\s,]+/).filter(Boolean)));
  const validRepositories = requestedRepositories.length > 0 && requestedRepositories.every(
    (repository) => /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*$/.test(repository),
  );

  function discard() {
    setName('');
    setAppSlug('');
    setAppId('');
    setRepositories('');
    setPermissions({});
    setError(null);
  }

  useSettingsDraftRegistration(
    DRAFT_IDS.app,
    Boolean(name || appSlug || appId || repositories || Object.keys(permissions).length || starting),
    discard,
  );

  // Let the draft registration become clean before leaving for GitHub.
  useEffect(() => {
    if (!setupUrl) return;
    navigate(setupUrl);
    setSetupUrl(null);
  }, [navigate, setupUrl]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!validRepositories) {
      setError('Enter at least one repository in owner/repo form.');
      return;
    }
    const connectionId = connectionIdFor(name);
    setStarting(true);
    setError(null);
    try {
      const begun = await sendJson<AppBeginResponse>(`${API}/github-app/begin`, 'POST', {
        requestId: requestIdFor(`app:${connectionId}`),
        connectionId,
        displayName: name.trim(),
        appSlug: appSlug.trim(),
        appId: appId.trim(),
        permittedRepositories: requestedRepositories,
        allowedOperations: editedOperations(DEFAULT_GITHUB_OPERATIONS, permissions),
      });
      window.sessionStorage.setItem(
        PENDING_APP_KEY,
        JSON.stringify({ connectionId: begun.connectionId, state: begun.state }),
      );
      discard();
      setStarting(false);
      setSetupUrl(begun.setupUrl);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start the GitHub App connection.');
      setStarting(false);
    }
  }

  return (
    <form aria-label="Connect GitHub App" className="space-y-3" onSubmit={submit}>
      <h4 className="text-base font-semibold text-slate-900 dark:text-white">Connect GitHub App</h4>
      <p className="text-sm text-slate-600 dark:text-slate-400">
        Enter explicit owner/repo names, separated by commas. You will install the App on GitHub,
        then return here. MoonMind verifies that each named repository belongs to that installation
        before saving this connection. Empty scope never grants access to all repositories.
      </p>
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium text-slate-700 dark:text-slate-200">Connection name</span>
        <input className={inputClass} value={name} onChange={(e) => setName(e.target.value)} required autoComplete="off" />
      </label>
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium text-slate-700 dark:text-slate-200">App name in its GitHub URL</span>
        <input className={inputClass} value={appSlug} onChange={(e) => setAppSlug(e.target.value)} required autoComplete="off" />
      </label>
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium text-slate-700 dark:text-slate-200">App ID</span>
        <input
          className={inputClass}
          value={appId}
          onChange={(e) => setAppId(e.target.value)}
          required
          inputMode="numeric"
          pattern="[0-9]+"
          autoComplete="off"
        />
      </label>
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium text-slate-700 dark:text-slate-200">Repositories this connection may use</span>
        <input
          className={inputClass}
          value={repositories}
          onChange={(e) => setRepositories(e.target.value)}
          placeholder="owner/repo, owner/other"
          required
          autoComplete="off"
        />
      </label>
      <PermissionFields
        current={DEFAULT_GITHUB_OPERATIONS}
        edits={permissions}
        onChange={setPermissions}
        showMerge
        disabled={starting}
      />
      <ErrorText>{error}</ErrorText>
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" type="submit" disabled={starting || !name.trim() || !appSlug.trim() || !appId.trim() || !validRepositories}>
          {starting ? 'Opening GitHub…' : 'Install on GitHub'}
        </Button>
        <Button variant="ghost" onClick={() => { discard(); onCancel(); }}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

function ConnectionDetail({
  connection,
  canRunProbe,
  onNotice,
  requestIdFor,
  settle,
  isStillSelected,
  onCommitted,
  onReload,
}: {
  connection: Connection;
  canRunProbe: boolean;
  onNotice?: ((notice: Notice | null) => void) | undefined;
  requestIdFor: (operation: string) => string;
  settle: (operation: string) => void;
  isStillSelected: (id: string) => boolean;
  onCommitted: (connection: Connection) => void;
  onReload: () => void;
}) {
  const [name, setName] = useState(connection.displayName);
  const [githubOwner, setGithubOwner] = useState(connection.githubOwner ?? '');
  const [permissions, setPermissions] = useState<PermissionEdits>({});
  const [token, setToken] = useState('');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [rotationPending, setRotationPending] = useState(false);
  const pendingUpdate = useRef<PendingUpdate | null>(null);
  const currentConnection = useRef(connection);
  currentConnection.current = connection;
  const [repository, setRepository] = useState('');
  const [assignError, setAssignError] = useState<string | null>(null);
  const [assigning, setAssigning] = useState(false);
  const assignments = connection.assignments ?? [];
  const isPat = connection.credentialKind === 'personal_access_token';
  const normalizedOwner = githubOwner.trim().toLowerCase();
  const isActive = connection.lifecycle === 'active';
  const permissionsChanged = Object.keys(permissions).length > 0;
  const changed =
    name.trim() !== connection.displayName ||
    normalizedOwner !== (connection.githubOwner ?? '') ||
    permissionsChanged ||
    token.length > 0 || rotationPending || pendingUpdate.current !== null;
  const assignmentChanged = Boolean(repository);

  function discardEdit() {
    pendingUpdate.current = null;
    setName(connection.displayName);
    setGithubOwner(connection.githubOwner ?? '');
    setPermissions({});
    setToken('');
    setRotationPending(false);
    setSaveError(null);
  }

  function discardAssignment() {
    settle(`assign:${connection.id}:${repository.trim().toLowerCase()}`);
    setRepository('');
    setAssignError(null);
  }

  useSettingsDraftRegistration(DRAFT_IDS.edit(connection.id), changed || saving, discardEdit);
  useSettingsDraftRegistration(
    DRAFT_IDS.assignment(connection.id),
    assignmentChanged || assigning,
    discardAssignment,
  );

  function acceptEdit(saved: Connection) {
    pendingUpdate.current = null;
    setRotationPending(false);
    if (currentConnection.current.policyRevision > saved.policyRevision) return false;
    setName(saved.displayName);
    setGithubOwner(saved.githubOwner ?? '');
    setPermissions({});
    onCommitted(saved);
    return true;
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || (rotationPending && !token)) return;
    const transient = token;
    setRotationPending(Boolean(transient));
    setToken('');
    setSaving(true);
    setSaveError(null);
    let body: UpdateBody | undefined;
    try {
      const fingerprint = await tokenFingerprint(transient);
      const previous = pendingUpdate.current;
      const sameIntent = previous && previous.name === name.trim() &&
        previous.githubOwner === normalizedOwner &&
        PERMISSION_CHOICES.every(({ key }) => previous.permissions[key] === permissions[key]) &&
        fingerprint !== null && previous.tokenFingerprint === fingerprint;
      body = sameIntent ? previous.body : {
        requestId: newRequestId(),
        // Reconcile/retry the original compare-and-set even after a refresh.
        expectedPolicyRevision: previous?.body.expectedPolicyRevision ?? connection.policyRevision,
      };
      if (!sameIntent) {
        if (name.trim() !== connection.displayName) body.displayName = name.trim();
        if (normalizedOwner !== (connection.githubOwner ?? '')) body.githubOwner = normalizedOwner || null;
        if (permissionsChanged) {
          body.allowedOperations = editedOperations(
            connection.allowedOperations, permissions,
          ) as NonNullable<UpdateBody['allowedOperations']>;
        }
      }
      pendingUpdate.current = { name: name.trim(), githubOwner: normalizedOwner, permissions, tokenFingerprint: fingerprint, body };
      const saved = await sendJson<Connection>(`${API}/${encodeURIComponent(connection.id)}`, 'PATCH', {
        ...body,
        ...(transient ? { token: transient } : {}),
      });
      const isCurrent = acceptEdit(saved);
      if (isCurrent && isStillSelected(connection.id)) {
        onNotice?.({ level: 'ok', text: transient ? 'Token replaced.' : 'Connection saved.' });
      }
    } catch (err) {
      if (err instanceof UncertainSaveError && body) {
        // A newer revision can belong to another writer. Only this request's
        // durable receipt establishes that our edit (especially rotation) saved.
        const committed = await updateCommitted(connection.id, body.requestId).catch(() => false);
        const current = committed ? await fetchConnection(connection.id).catch(() => null) : null;
        if (current) {
          acceptEdit(current);
          return;
        }
        if (isStillSelected(connection.id)) {
          setSaveError(
            transient
              ? 'The change could not be confirmed. Enter the token again to retry; changed input starts a new request.'
              : 'The change could not be confirmed. Save again to retry; changed input starts a new request.',
          );
        }
      } else if (err instanceof ApiError) {
        pendingUpdate.current = null;
        if (isStillSelected(connection.id)) {
          setSaveError(
            err.status === 409 && err.message.startsWith('REPOSITORY_POLICY_CONFLICT')
              ? 'This connection changed since it was loaded. Your edits are kept; review the current version and save again. Re-enter any new token.'
              : err.status === 401
                ? 'Your session ended. Sign in again, then re-enter the token.'
                : err.message,
          );
        }
        if (err.status === 409) onReload();
      } else if (isStillSelected(connection.id)) {
        setSaveError('Could not prepare the change. Re-enter any new token and try again.');
      }
    } finally {
      setSaving(false);
    }
  }

  /** Disable or re-enable; disabling keeps every record, so it is undone by Enable. */
  async function setLifecycle(action: 'disable' | 'enable') {
    const operation = `${action}:${connection.id}`;
    try {
      const saved = await sendJson<Connection>(`${API}/${encodeURIComponent(connection.id)}/${action}`, 'POST', {
        requestId: requestIdFor(operation),
      });
      settle(operation);
      onCommitted(saved);
      if (isStillSelected(connection.id)) {
        onNotice?.({
          level: 'ok',
          text: action === 'disable'
            ? `${saved.displayName} disabled. Workflows cannot use it until you choose Enable connection.`
            : `${saved.displayName} enabled.`,
        });
      }
    } catch (err) {
      if (err instanceof ApiError) settle(operation);
      if (isStillSelected(connection.id)) {
        setSaveError(err instanceof Error ? err.message : `Could not ${action} the connection.`);
      }
    }
  }

  async function assign(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = repository.trim();
    const operation = `assign:${connection.id}:${target.toLowerCase()}`;
    setAssigning(true);
    setAssignError(null);
    try {
      const saved = await sendJson<Connection>(
        `${API}/${encodeURIComponent(connection.id)}/assignments`,
        'POST',
        {
          requestId: requestIdFor(operation),
          repository: target,
        },
      );
      settle(operation);
      onCommitted(saved);
      if (isStillSelected(connection.id)) {
        setRepository('');
      }
    } catch (err) {
      if (err instanceof ApiError) settle(operation);
      if (isStillSelected(connection.id)) {
        setAssignError(
          err instanceof UncertainSaveError
            ? 'The assignment could not be confirmed. Existing assignments are unchanged; try again.'
            : err instanceof Error
              ? err.message
              : 'Could not assign the repository.',
        );
      }
      if (err instanceof UncertainSaveError) onReload();
    } finally {
      setAssigning(false);
    }
  }

  async function unassign(repositoryName: string, providerRepoId: string) {
    const operation = `unassign:${connection.id}:${providerRepoId}`;
    try {
      const saved = await sendJson<Connection>(
        `${API}/${encodeURIComponent(connection.id)}/assignments/remove`,
        'POST',
        { requestId: requestIdFor(operation), providerRepoId, repository: repositoryName },
      );
      settle(operation);
      onCommitted(saved);
    } catch (err) {
      if (err instanceof ApiError) settle(operation);
      if (isStillSelected(connection.id)) {
        setAssignError(err instanceof Error ? err.message : 'Could not remove the assignment.');
      }
    }
  }

  const metadata = [
    connection.account ? `Account ${connection.account}` : null,
    connection.installationId ? `Installation ${connection.installationId}` : null,
    isActive ? null : 'Disabled: workflows cannot use it',
  ].filter(Boolean);

  return (
    <div className="source-control-detail-grid" aria-label={`${connection.displayName} details`}>
      <div className="min-w-0 space-y-4">
        {metadata.length > 0 ? (
          <p className="text-sm text-slate-600 dark:text-slate-400">{metadata.join(' · ')}</p>
        ) : null}
        {connection.credentialKind === 'github_app' && (connection.permittedRepositories ?? []).length > 0 ? (
          <p className="text-xs text-slate-500 dark:text-slate-400">
            Installation limited to {(connection.permittedRepositories ?? []).join(', ')}
          </p>
        ) : null}

        <section aria-label="Repository access" className="space-y-2">
          <h5 className="text-sm font-semibold text-slate-800 dark:text-slate-100">Repository access</h5>
          <p className="text-xs text-slate-600 dark:text-slate-400">
            {connection.githubOwner
              ? `Workflows use this token for repositories owned by ${connection.githubOwner}. Individual repository assignments take precedence.`
              : 'Assigned repositories inherit this connection’s permissions.'}
          </p>
          {assignments.length === 0 && !connection.githubOwner ? (
            <p className="text-sm text-slate-600 dark:text-slate-400">
              No repositories assigned. Workflows cannot use this connection until you
              {isPat && connection.hostingService === 'github' ? ' set a GitHub owner or assign a repository.' : ' assign a repository.'}
            </p>
          ) : null}
          {assignments.length > 0 ? (
            <ul className="flex flex-wrap gap-2">
              {assignments.map((assignment) => (
                <li
                  key={assignment.providerRepoId ?? assignment.repository}
                  className="source-control-chip source-control-chip--action"
                >
                  <span className="min-w-0 break-words">
                    {assignment.repository}
                    <span className="ml-2 text-xs text-slate-500">
                      {permissionSummary(connection)}
                    </span>
                  </span>
                  {assignment.providerRepoId ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`Remove ${assignment.repository}`}
                      onClick={() => void unassign(assignment.repository, assignment.providerRepoId as string)}
                    >
                      Remove
                    </Button>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : null}
          {isActive ? (
            <form aria-label="Assign repository" className="flex flex-col gap-2 sm:flex-row sm:items-end" onSubmit={assign}>
              <label className="flex min-w-0 flex-1 flex-col gap-1 text-sm">
                <span className="font-medium text-slate-700 dark:text-slate-200">Assign repository (owner/repo)</span>
                <input className={inputClass} value={repository} onChange={(e) => setRepository(e.target.value)} required autoComplete="off" />
              </label>
              <Button variant="secondary" type="submit" disabled={assigning || !repository.trim()}>
                {assigning ? 'Checking…' : 'Assign'}
              </Button>
              {assignmentChanged ? (
                <Button variant="ghost" onClick={discardAssignment} disabled={assigning}>
                  Cancel assignment
                </Button>
              ) : null}
            </form>
          ) : null}
          <ErrorText>{assignError}</ErrorText>
        </section>

        <GithubTokenProbePanel
          connection={connection}
          canRunProbe={canRunProbe}
          onNotice={onNotice}
          initialRepo={assignments[0]?.repository ?? connection.permittedRepositories?.[0] ?? ''}
        />
      </div>

      <div className="min-w-0">
        <form aria-label="Edit connection" className="space-y-3" onSubmit={save}>
          <h5 className="text-sm font-semibold text-slate-800 dark:text-slate-100">Edit connection</h5>
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium text-slate-700 dark:text-slate-200">Connection name</span>
            <input className={inputClass} value={name} disabled={saving} onChange={(e) => setName(e.target.value)} required autoComplete="off" />
          </label>
          {isPat && connection.hostingService === 'github' ? (
            <GithubOwnerField value={githubOwner} onChange={setGithubOwner} disabled={saving} />
          ) : null}
          <PermissionFields
            current={connection.allowedOperations}
            edits={permissions}
            onChange={setPermissions}
            showMerge={connection.hostingService === 'github'}
            disabled={saving}
          />
          {isPat ? (
            <label className="flex flex-col gap-1 text-sm">
              <span className="font-medium text-slate-700 dark:text-slate-200">Replace token (optional)</span>
              <input
                className={inputClass}
                type="password"
                value={token}
                disabled={saving}
                onChange={(e) => setToken(e.target.value)}
                autoComplete="off"
                spellCheck={false}
              />
            </label>
          ) : null}
          <ErrorText>{saveError}</ErrorText>
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" type="submit" disabled={saving || !changed || !name.trim() || (rotationPending && !token)}>
              {saving ? 'Saving…' : 'Save changes'}
            </Button>
            {changed ? (
              <Button variant="ghost" onClick={discardEdit} disabled={saving}>
                Cancel changes
              </Button>
            ) : null}
            <Button
              variant="secondary"
              onClick={() => void setLifecycle(isActive ? 'disable' : 'enable')}
            >
              {isActive ? 'Disable connection' : 'Enable connection'}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default SourceControlConnections;
