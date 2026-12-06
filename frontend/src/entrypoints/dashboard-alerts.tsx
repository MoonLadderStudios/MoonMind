import { useQuery } from "@tanstack/react-query";

import type { components } from "../generated/openapi";
import { fetchApiResponse } from "../lib/api/client";

type ProviderProfileResponse = Pick<
  components["schemas"]["ProviderProfileResponse"],
  "profile_id" | "enabled" | "launch_ready"
>;

// GitHub access is not a first-run prerequisite: scratch work needs no PAT,
// and repository work reports its own missing connection when it runs
// (MoonLadderStudios/MoonMind#4023).
export function DashboardAlerts() {
  const {
    data: profilesData,
    isLoading: profilesLoading,
    isError: profilesError,
  } = useQuery<ProviderProfileResponse[]>({
    queryKey: ["provider-profiles"],
    queryFn: async () => {
      const response = await fetchApiResponse(
        "/api/v1/provider-profiles",
        { headers: { Accept: "application/json" } },
        () => "Failed to fetch provider profiles",
      );
      return response.json();
    },
  });

  if (profilesLoading || (!profilesData && !profilesError)) {
    return null;
  }

  if (profilesError) {
    return (
      <div className="notice notice-warning" style={{ marginBottom: "20px" }}>
        MoonMind could not verify provider profile readiness. Review Provider
        Profiles in Settings.
        <div style={{ marginTop: "12px" }}>
          <a
            href="/settings/providers-secrets"
            className="mm-button mm-button--secondary mm-button--sm"
          >
            Open Settings
          </a>
        </div>
      </div>
    );
  }

  const needsProviderProfileSetup = !(
    profilesData?.some((profile) => profile.launch_ready) ?? false
  );

  if (!needsProviderProfileSetup) {
    return null;
  }

  return (
    <div className="notice notice-warning" style={{ marginBottom: "20px" }}>
      <strong>First-Run Setup:</strong> Complete setup before running agent
      tasks.
      <ul
        style={{ marginTop: "8px", marginLeft: "20px", listStyleType: "disc" }}
      >
        <li>Set up and enable at least one provider profile in Settings.</li>
      </ul>
      <div style={{ marginTop: "12px" }}>
        <a
          href="/settings/providers-secrets"
          className="mm-button mm-button--secondary mm-button--sm"
        >
          Open Settings
        </a>
      </div>
    </div>
  );
}
export default DashboardAlerts;
