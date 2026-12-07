import type { QueryClient } from '@tanstack/react-query';

// The dashboard serves every page from one QueryClient. A resource that more
// than one page reads is keyed under one prefix here, so the page that saves it
// invalidates every reader: an unmounted reader (Create, while the operator is
// on Settings or Skills) refetches when the operator returns, instead of
// showing its cached copy until a reload or the end of its stale window.

/** Saved Provider Profiles as Settings lists them; every profile read is keyed under it. */
export const PROVIDER_PROFILE_QUERY_KEY = ['provider-profiles'] as const;

/** The same profiles with their execution selection, as Create lists them. */
export const PROVIDER_PROFILE_EXECUTION_QUERY_KEY = [
  ...PROVIDER_PROFILE_QUERY_KEY,
  'include-execution',
] as const;

/** Every saved-profile list. Creation choices sit under the same prefix but are not one. */
export const PROVIDER_PROFILE_LIST_QUERY_KEYS = [
  PROVIDER_PROFILE_QUERY_KEY,
  PROVIDER_PROFILE_EXECUTION_QUERY_KEY,
] as const;

/** Every Skill catalog read is keyed under it. */
export const SKILLS_QUERY_KEY = ['skills'] as const;

/** `/api/ui/info`, whose server-built dashboard config seeds Create's defaults. */
export const DASHBOARD_UI_INFO_QUERY_KEY = ['dashboard-ui-info'] as const;

/**
 * Refresh every reader of saved settings: the settings catalog, and the
 * dashboard config the server builds from those settings, which includes the
 * new-work default Create starts from.
 */
export async function invalidateSavedSettings(queryClient: QueryClient): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ['settings-catalog'] }),
    queryClient.invalidateQueries({ queryKey: DASHBOARD_UI_INFO_QUERY_KEY }),
  ]);
}
