import { describe, expect, it, vi } from "vitest";

import {
  workflowDetailHref,
  workflowListApiQueryFromContext,
  workflowListContextParams,
  workflowListHrefFromContext,
} from "./workflowListContext";

describe("workflowListContextParams", () => {
  it("preserves supported workflow list filters for detail sidebar queries", () => {
    const params = workflowListContextParams(
      new URLSearchParams(
        "source=temporal&integration=jira&repo=MoonMind&state=executing&limit=10",
      ),
    );

    expect(params.toString()).toBe(
      "source=temporal&integration=jira&repo=MoonMind&state=executing&limit=10",
    );
  });

  it("preserves repeated exact profile IDs including commas through API and return links", () => {
    const params = new URLSearchParams("providerProfileIdIn=account%2Cprimary&providerProfileIdIn=other&providerProfileIdNotIn=excluded%2Cone&providerProfileStateNotIn=pending&targetRuntimeIn=codex_cli");
    const detail = workflowDetailHref("wf-1", params);
    const context = new URL(detail, "https://example.test").searchParams;
    const back = new URL(workflowListHrefFromContext(context), "https://example.test").searchParams;
    const api = new URLSearchParams(workflowListApiQueryFromContext(context));
    for (const result of [context, back, api]) {
      expect(result.getAll("providerProfileIdIn")).toEqual(["account,primary", "other"]);
      expect(result.getAll("providerProfileIdNotIn")).toEqual(["excluded,one"]);
      expect(result.get("providerProfileStateNotIn")).toBe("pending");
      expect(result.get("targetRuntimeIn")).toBe("codex_cli");
    }
  });

  it("drops parameters that are not part of the workflow list context", () => {
    const params = workflowListContextParams(
      new URLSearchParams("integration=jira&unknown=value"),
    );

    expect(params.toString()).toBe("integration=jira");
  });

  it("normalizes a list route query into the matching executions API query", () => {
    const query = workflowListApiQueryFromContext(
      new URLSearchParams(
        "stateIn=executing&limit=50&progressSignalIn=awaiting_external&unsafe=1",
      ),
    );

    expect(query).toBe(
      "source=temporal&pageSize=50&stateIn=executing&progressSignalIn=awaiting_external",
    );
  });

  it("converts API-style pageSize to table limit when linking back to the workflow list", () => {
    const href = workflowListHrefFromContext(
      new URLSearchParams("source=temporal&pageSize=100&stateIn=completed&nextPageToken=page-2"),
      { markDetailReturn: true },
    );

    expect(href).toBe("/workflows?stateIn=completed&limit=100&returnFromWorkflowDetail=1");
  });

  it("MoonLadderStudios/MoonMind#4640 round-trips Provider Profile filters through list/detail context", () => {
    const listQuery =
      "providerProfileNotIn=acct-1&providerProfileStateNotIn=not_applicable&targetRuntimeIn=codex_cli&limit=50";
    const detailHref = workflowDetailHref("wf-1", new URLSearchParams(listQuery));

    expect(detailHref).toBe(
      "/workflows/wf-1?providerProfileNotIn=acct-1&providerProfileStateNotIn=not_applicable&targetRuntimeIn=codex_cli&limit=50&source=temporal",
    );
    const backHref = workflowListHrefFromContext(
      new URLSearchParams(detailHref.split("?")[1]),
      { markDetailReturn: true },
    );
    expect(backHref).toBe(
      "/workflows?providerProfileNotIn=acct-1&providerProfileStateNotIn=not_applicable&targetRuntimeIn=codex_cli&limit=50&returnFromWorkflowDetail=1",
    );
    expect(workflowListApiQueryFromContext(new URLSearchParams("providerProfileBlank=true"))).toBe(
      "source=temporal&pageSize=25&providerProfileBlank=true",
    );
  });

  it("keeps picked dates in links but sends the local day's instants to the API", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    try {
      const listQuery = "finishedFrom=2026-12-01&finishedTo=2026-12-01&limit=25";
      const detailHref = workflowDetailHref("wf-1", new URLSearchParams(listQuery));
      const context = new URLSearchParams(detailHref.split("?")[1]);

      expect(context.get("finishedFrom")).toBe("2026-12-01");
      expect(workflowListHrefFromContext(context)).toBe(`/workflows?${listQuery}`);
      const api = new URLSearchParams(workflowListApiQueryFromContext(context));
      expect(api.get("finishedFrom")).toBe("2026-12-01T08:00:00.000Z");
      expect(api.get("finishedTo")).toBe("2026-12-02T07:59:59.999999Z");
    } finally {
      vi.unstubAllEnvs();
    }
  });
});
