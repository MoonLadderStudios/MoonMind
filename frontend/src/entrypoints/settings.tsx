import { Button } from '../components/Button';
import { runtimeUnavailableReason } from "../runtime/runtimeTargets";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Navigate, useLocation, useSearchParams } from 'react-router-dom';

import type { BootPayload } from '../boot/parseBootPayload';
import { LoadingPlaceholder } from '../components/dashboard/LoadingPlaceholder';
import { PageHeader } from '../components/dashboard/PageHeader';
import { SecretManager } from '../components/secrets/SecretManager';
import { ConfigurationAlert, healthTargetId, type HealthTarget } from '../components/settings/ConfigurationHealthSummary';
import { NewWorkDefaultsCard } from '../components/settings/NewWorkDefaultsCard';
import { useDashboardToast } from '../components/dashboard/DashboardToast';
import {
  GeneratedSettingsSection, fetchCatalog,
} from '../components/settings/GeneratedSettingsSection';
import {
  OperationsSettingsSection,
  type WorkerPauseConfig,
} from '../components/settings/OperationsSettingsSection';
import {
  ALL_RUNTIMES_FILTER_VALUE,
  fetchProviderProfiles,
  PROVIDER_PROFILE_DRAFT_ID,
  ProviderProfilesManager,
  type ProviderProfile,
} from '../components/settings/ProviderProfilesManager';
import { PROVIDER_PROFILE_QUERY_KEY } from '../lib/sharedQueryKeys';
import { SourceControlConnections } from '../components/settings/SourceControlConnections';
import {
  SettingsDraftGuardProvider,
  useSettingsDraftGuard,
} from '../components/settings/SettingsDraftGuard';
import { fetchApiResponse } from '../lib/api/client';
import { filterSettingsQueryForTarget } from '../lib/dashboardRoutes';
import { resetDashboardPreferences } from '../utils/dashboardPreferences';

import { NEW_WORK_DEFAULT_KEYS } from '../lib/settingsDestinations';

const NON_PROFILE_OWNING_RUNTIMES = new Set(['omnigent']);

interface Notice {
  level: 'ok' | 'error';
  text: string;
}

interface SecretMetadata {
  slug: string;
  status: string;
  details: Record<string, unknown>;
  createdAt: string;
  updatedAt?: string;
}

interface SecretsListResponse {
  items: SecretMetadata[];
}

interface SettingsInitialData {
  workerPause?: WorkerPauseConfig | null;
  runtimeConfig?: {
    system?: {
      defaultTaskModelByRuntime?: Record<string, string>;
      supportedRuntimes?: string[];
    };
  };
}

function settingsInitialData(payload: BootPayload): SettingsInitialData {
  return (payload.initialData as SettingsInitialData | undefined) ?? {};
}

function SettingsPageFrame({
  title,
  description,
  children,
}: {
  title: string;
  description: string;
  children: ReactNode;
}) {
  const { hash } = useLocation();
  useEffect(() => {
    const target = document.getElementById(hash.slice(1));
    if (target instanceof HTMLDetailsElement) target.open = true;
    target?.scrollIntoView?.({ block: 'start' });
  }, [hash]);
  return (
    <div className="settings-page mx-auto w-full space-y-6 px-4 py-6 sm:px-6 lg:px-8">
      <PageHeader eyebrow="Configuration" title={title} description={description} />
      {children}
    </div>
  );
}

function NoticeBanner({ notice }: { notice: Notice | null }) {
  if (!notice) return null;
  return (
    <div
      className={`rounded-3xl border px-5 py-4 text-sm shadow-sm ${
        notice.level === 'error'
          ? 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-900/50 dark:bg-rose-900/20 dark:text-rose-400'
          : 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-900/50 dark:bg-emerald-900/20 dark:text-emerald-400'
      }`}
    >
      {notice.text}
    </div>
  );
}

function ProvidersSecretsSettingsContent({ payload }: { payload: BootPayload }) {
  const queryClient = useQueryClient();
  const { requestDeparture } = useSettingsDraftGuard();
  const [searchParams, setSearchParams] = useSearchParams();
  const toast = useDashboardToast();
  const onNotice = useCallback((notice: Notice | null) => {
    if (notice) (notice.level === 'ok' ? toast.success : toast.error)({ title: notice.text });
  }, [toast]);
  const [focusTarget, setFocusTarget] = useState<HealthTarget | null>(null);
  const catalogQuery = useQuery({ queryKey: ['settings-catalog'], queryFn: fetchCatalog });
  const catalogDescriptors = Object.values(catalogQuery.data?.categories ?? {}).flat();
  const newWorkDefaults = {
    runtime: catalogDescriptors.find((d) => d.key === 'workflow.default_runtime')?.effective_value as string | null ?? null,
    profileRef: catalogDescriptors.find((d) => d.key === 'workflow.default_provider_profile_ref')?.effective_value as string | null ?? null,
  };
  const runtimeSystemConfig = settingsInitialData(payload).runtimeConfig?.system ?? {};
  const defaultTaskModelByRuntime = runtimeSystemConfig.defaultTaskModelByRuntime ?? {};
  const supportedRuntimes = runtimeSystemConfig.supportedRuntimes ?? [];
  const providerProfileRuntimeFilter =
    searchParams.get('runtime')?.trim() || ALL_RUNTIMES_FILTER_VALUE;

  const secretsQuery = useQuery<SecretsListResponse>({
    queryKey: ['secrets'],
    queryFn: async () => {
      const response = await fetchApiResponse(
        '/api/v1/secrets',
        { headers: { Accept: 'application/json' } },
        'Failed to fetch secrets',
      );
      return response.json();
    },
  });

  const providerProfilesQuery = useQuery<ProviderProfile[]>({
    queryKey: PROVIDER_PROFILE_QUERY_KEY,
    queryFn: fetchProviderProfiles,
  });

  const allProviderProfiles = providerProfilesQuery.data ?? [];
  const providerProfileRuntimeOptions = useMemo(() => {
    const runtimeIds: string[] = [];
    for (const runtimeId of [
      ...supportedRuntimes,
      ...allProviderProfiles.map((profile) => profile.runtime_id ?? ''),
    ]) {
      const canonical = String(runtimeId ?? '').trim();
      if (
        canonical &&
        !runtimeUnavailableReason(canonical) &&
        !NON_PROFILE_OWNING_RUNTIMES.has(canonical) &&
        !runtimeIds.includes(canonical)
      ) {
        runtimeIds.push(canonical);
      }
    }
    return runtimeIds;
  }, [allProviderProfiles, supportedRuntimes]);
  const visibleProviderProfiles =
    providerProfileRuntimeFilter === ALL_RUNTIMES_FILTER_VALUE
      ? allProviderProfiles
      : allProviderProfiles.filter(
          (profile) => profile.runtime_id === providerProfileRuntimeFilter,
        );

  const selectRuntime = (runtimeId: string | undefined, afterSelection?: () => void) => {
    const nextRuntime = runtimeId ?? ALL_RUNTIMES_FILTER_VALUE;
    if (nextRuntime === providerProfileRuntimeFilter) { afterSelection?.(); return; }
    requestDeparture(() => {
      setSearchParams((current) => {
        const next = new URLSearchParams(current);
        if (nextRuntime === ALL_RUNTIMES_FILTER_VALUE) next.delete('runtime');
        else next.set('runtime', nextRuntime);
        return next;
      });
      afterSelection?.();
    }, 'Change the Harness filter? Your unsaved Provider Profile draft will be discarded.', [
      PROVIDER_PROFILE_DRAFT_ID,
    ]);
  };

  const navigateToProblem = (target: HealthTarget) => {
    const profile = allProviderProfiles.find((p) => p.profile_id === target.id);
    if (target.kind === 'profile' && providerProfileRuntimeFilter !== ALL_RUNTIMES_FILTER_VALUE &&
        profile?.runtime_id !== providerProfileRuntimeFilter) {
      selectRuntime(undefined, () => setFocusTarget(target));
    } else setFocusTarget(target);
  };
  useEffect(() => {
    if (!focusTarget) return;
    const element = document.getElementById(healthTargetId(focusTarget));
    if (element) {
      element.scrollIntoView?.({ block: 'center' });
      element.focus({ preventScroll: true });
      setFocusTarget(null);
    }
  }, [focusTarget, providerProfileRuntimeFilter]);

  return (
    <SettingsPageFrame
      title="Providers & Secrets"
      description="Manage Provider Profiles and the secrets they use. Secret values are never shown after they are saved."
    >
      <ConfigurationAlert
        newWorkDefaults={newWorkDefaults}
        onNavigate={navigateToProblem}
        providerProfiles={allProviderProfiles}
        secrets={secretsQuery.data?.items ?? []}
        isLoading={providerProfilesQuery.isLoading || secretsQuery.isLoading || catalogQuery.isLoading}
        isError={providerProfilesQuery.isError || secretsQuery.isError || catalogQuery.isError}
        canWriteProviderProfiles
        canRunGithubTokenProbe
      />

      {providerProfilesQuery.isLoading ? (
        <LoadingPlaceholder surface="settings" region="provider profiles" variant="table" density="compact" preserveContext />
      ) : providerProfilesQuery.isError ? (
        <div className="rounded-3xl border border-rose-200 bg-rose-50 p-6 text-sm text-rose-700 shadow-sm dark:border-rose-900/50 dark:bg-rose-900/20 dark:text-rose-400">
          Failed to load provider profiles.
        </div>
      ) : (
        <ProviderProfilesManager
          profiles={visibleProviderProfiles}
          secretSlugs={(secretsQuery.data?.items ?? []).map((secret) => secret.slug)}
          secretStatusBySlug={Object.fromEntries((secretsQuery.data?.items ?? []).map((secret) => [secret.slug, secret.status]))}
          onNotice={onNotice}
          queryClient={queryClient}
          defaultTaskModelByRuntime={defaultTaskModelByRuntime}
          selectedRuntimeId={providerProfileRuntimeFilter === ALL_RUNTIMES_FILTER_VALUE ? undefined : providerProfileRuntimeFilter}
          runtimeFilterOptions={providerProfileRuntimeOptions}
          onSelectRuntimeId={selectRuntime}
        />
      )}

      <NewWorkDefaultsCard />
      <AdvancedSettings id="new-work-defaults-advanced" label="Advanced new work defaults, reset and audit">
        <GeneratedSettingsSection keys={NEW_WORK_DEFAULT_KEYS} title="New Work Defaults" description="Inspect resolved values, reset overrides, and review changes. Defaults apply to new work, not retained runs." />
      </AdvancedSettings>

      {secretsQuery.isLoading ? (
        <LoadingPlaceholder surface="settings" region="managed secrets" variant="table" density="compact" preserveContext />
      ) : secretsQuery.isError ? (
        <div className="rounded-3xl border border-rose-200 bg-rose-50 p-6 text-sm text-rose-700 shadow-sm dark:border-rose-900/50 dark:bg-rose-900/20 dark:text-rose-400">
          Failed to load managed secrets.
        </div>
      ) : (
        <SecretManager
          secrets={secretsQuery.data?.items ?? []}
          onNotice={onNotice}
          queryClient={queryClient}
        />
      )}

      <SourceControlConnections canRunProbe onNotice={onNotice} />
    </SettingsPageFrame>
  );
}

export function ProvidersSecretsSettingsPage({ payload }: { payload: BootPayload }) {
  return (
    <SettingsDraftGuardProvider>
      <ProvidersSecretsSettingsContent payload={payload} />
    </SettingsDraftGuardProvider>
  );
}

function AdvancedSettings({ id, label, children }: { id: string; label: string; children: ReactNode }) {
  const { hash } = useLocation();
  const [opened, setOpened] = useState(hash === `#${id}`);
  const [loaded, setLoaded] = useState(opened);
  useEffect(() => { if (hash === `#${id}`) { setOpened(true); setLoaded(true); } }, [hash, id]);
  // A flat disclosure: a divider and heading-sized summary separate it, so the
  // generated settings inside do not sit in a card within a card.
  return <details id={id} open={opened} onToggle={event => { setOpened(event.currentTarget.open); if (event.currentTarget.open) setLoaded(true); }} className="border-t border-mm-border/80 pt-6">
    <summary className="cursor-pointer text-lg font-semibold text-slate-900 dark:text-white">{label}</summary>
    {loaded ? <div className="mt-5">{children}</div> : null}
  </details>;
}

function DashboardPreferencesSettings() {
  const [notice, setNotice] = useState<Notice | null>(null);
  return <section id="dashboard-preferences" className="space-y-3 border-t border-mm-border/80 pt-6">
    <h3 className="text-lg font-semibold text-slate-900 dark:text-white">Dashboard preferences</h3>
    <p className="max-w-3xl text-sm text-slate-600 dark:text-slate-400">Clear browser-local list layouts, selected workflows and recurring schedules, and other dashboard choices. Saved server configuration is unchanged.</p>
    <Button variant="ghost" onClick={() => {
      resetDashboardPreferences();
      setNotice({ level: 'ok', text: 'Dashboard preferences reset.' });
    }}>Reset dashboard preferences</Button>
    <NoticeBanner notice={notice} />
  </section>;
}

export function OperationsSettingsPage({ payload }: { payload: BootPayload }) {
  const workerPauseConfig = settingsInitialData(payload).workerPause ?? null;

  return (
    <SettingsDraftGuardProvider>
      <SettingsPageFrame
        title="Operations"
        description="Update MoonMind, pause or resume workers, and adjust advanced settings."
      >
        <OperationsSettingsSection workerPauseConfig={workerPauseConfig} />
        {/* Operations is an advanced page throughout, so these settings need no
            disclosure. Redirects and setting links still target #advanced. */}
        <div id="advanced" className="border-t border-mm-border/80 pt-6">
          <GeneratedSettingsSection excludeKeys={NEW_WORK_DEFAULT_KEYS} title="Advanced settings" />
        </div>
        <DashboardPreferencesSettings />
      </SettingsPageFrame>
    </SettingsDraftGuardProvider>
  );
}

export function SettingsEntryPage(_props: { payload: BootPayload }) {
  const { search } = useLocation();
  return <Navigate to={filterSettingsQueryForTarget(search, '/settings/providers-secrets')} replace />;
}
