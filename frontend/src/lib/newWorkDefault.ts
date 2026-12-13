import type { ProviderProfile } from '../components/settings/ProviderProfilesManager';

export type NewWorkDefaultProfile = Pick<ProviderProfile, 'profile_id'> &
  Partial<Pick<ProviderProfile, 'runtime_id' | 'enabled' | 'is_default' | 'priority' | 'readiness'>>;

export interface NewWorkDefaults {
  runtime: string | null;
  profileRef: string | null;
}

export interface NewWorkDefaultProblem {
  message: string;
  action: 'Change default' | 'Add profile';
}

/**
 * The account the launch path gives new work that chooses no harness or
 * profile: the saved profile, even when unavailable, else the saved harness's
 * enabled profiles by preferred, then priority, then ID. An empty string means
 * that harness has no enabled profile; null means the saved harness (OpenCode)
 * names no account.
 */
export function newWorkDefaultProfileId(
  defaults: NewWorkDefaults,
  profiles: NewWorkDefaultProfile[],
): string | null {
  if (defaults.profileRef) return defaults.profileRef;
  if (defaults.runtime !== 'codex_cli' && defaults.runtime !== 'claude_code') return null;
  // Like Create's Harness filter, a profile without a runtime serves any Harness.
  return profiles.filter((profile) => profile.enabled !== false &&
    (!profile.runtime_id || profile.runtime_id === defaults.runtime))
    .sort((left, right) => Number(Boolean(right.is_default)) - Number(Boolean(left.is_default)) ||
      (right.priority ?? 0) - (left.priority ?? 0) ||
      (left.profile_id < right.profile_id ? -1 : left.profile_id > right.profile_id ? 1 : 0))[0]?.profile_id ?? '';
}

export function newWorkDefaultProblem(
  defaults: NewWorkDefaults,
  profiles: NewWorkDefaultProfile[],
): NewWorkDefaultProblem | null {
  const profileId = newWorkDefaultProfileId(defaults, profiles);
  const selected = profiles.find((profile) => profile.profile_id === profileId);
  if (defaults.profileRef && (!selected || selected.enabled === false)) {
    return {
      message: `New work defaults to ${defaults.profileRef}, which is ${selected ? 'disabled' : 'missing'}.`,
      action: 'Change default',
    };
  }
  if (profileId === '') {
    return {
      message: `New work defaults to ${defaults.runtime === 'codex_cli' ? 'Codex' : 'Claude Code'}, which has no enabled profile.`,
      action: 'Add profile',
    };
  }
  if (selected?.readiness?.status === 'blocked') {
    return {
      message: `New work defaults to ${selected.profile_id}, which is not launch-ready: ${selected.readiness.summary}`,
      action: 'Change default',
    };
  }
  return null;
}
