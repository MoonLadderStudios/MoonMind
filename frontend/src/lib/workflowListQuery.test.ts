// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  buildWorkflowListQueryKey,
  buildWorkflowListQueryParams,
  workflowListQueryString,
} from './workflowListQuery';

describe('workflowListQuery', () => {
  it('normalizes equivalent table and sidebar list contexts to the same query identity', () => {
    const tableParams = buildWorkflowListQueryParams(
      new URLSearchParams('source=temporal&limit=25&stateIn=completed&repoContains=moon%2Frepo'),
    );
    const sidebarParams = buildWorkflowListQueryParams(
      new URLSearchParams('repoContains=moon%2Frepo&stateIn=completed&pageSize=25&source=temporal'),
    );

    expect(workflowListQueryString(tableParams)).toBe(
      'source=temporal&pageSize=25&stateIn=completed&repoContains=moon%2Frepo',
    );
    expect(workflowListQueryString(sidebarParams)).toBe(workflowListQueryString(tableParams));
    expect(buildWorkflowListQueryKey(sidebarParams)).toEqual(
      buildWorkflowListQueryKey(tableParams),
    );
  });

  it('distinguishes a comma-containing exact profile ID from legacy CSV membership', () => {
    const exact = buildWorkflowListQueryParams(new URLSearchParams('providerProfileIdIn=account%2Cprimary&providerProfileIdIn=second&providerProfileIdNotIn=third%2Cone'));
    const legacy = buildWorkflowListQueryParams(new URLSearchParams('providerProfileIn=account%2Cprimary'));
    expect(exact.getAll('providerProfileIdIn')).toEqual(['account,primary', 'second']);
    expect(exact.getAll('providerProfileIdNotIn')).toEqual(['third,one']);
    expect(buildWorkflowListQueryKey(exact)).not.toEqual(buildWorkflowListQueryKey(legacy));
  });

  it('keeps non-matching list contexts on separate cache identities', () => {
    const currentPage = buildWorkflowListQueryParams(
      new URLSearchParams('source=temporal&pageSize=25&stateIn=completed&nextPageToken=page-2'),
    );
    const firstPage = buildWorkflowListQueryParams(
      new URLSearchParams('source=temporal&pageSize=25&stateIn=completed'),
    );

    expect(buildWorkflowListQueryKey(currentPage)).not.toEqual(
      buildWorkflowListQueryKey(firstPage),
    );
  });

  it('drops unsafe payload and mode parameters before generating query identity', () => {
    const params = buildWorkflowListQueryParams(
      new URLSearchParams(
        'source=temporal&workflowListDisplayMode=hidden&rawPrompt=secret&draft=full&token=abc&stateIn=executing',
      ),
    );

    expect(workflowListQueryString(params)).toBe('source=temporal&pageSize=25&stateIn=executing');
  });

  it('MoonLadderStudios/MoonMind#4640 keeps Provider Profile IDs, states, and legacy runtime distinct', () => {
    const params = buildWorkflowListQueryParams(
      new URLSearchParams(
        'targetRuntimeIn=codex_cli&providerProfileStateIn=pending&providerProfileIn=acct-1%2Cacct-2&source=temporal',
      ),
    );

    expect(workflowListQueryString(params)).toBe(
      'source=temporal&pageSize=25&providerProfileIn=acct-1%2Cacct-2&providerProfileStateIn=pending&targetRuntimeIn=codex_cli',
    );
    const profileOnly = buildWorkflowListQueryParams(
      new URLSearchParams('source=temporal&providerProfileIn=acct-1'),
    );
    const runtimeOnly = buildWorkflowListQueryParams(
      new URLSearchParams('source=temporal&targetRuntimeIn=acct-1'),
    );
    expect(buildWorkflowListQueryKey(profileOnly)).not.toEqual(buildWorkflowListQueryKey(runtimeOnly));
  });

  describe('date filter bounds', () => {
    afterEach(() => {
      vi.unstubAllEnvs();
    });

    it('sends every picked date as the instants bounding that local day', () => {
      vi.stubEnv('TZ', 'America/Los_Angeles');
      const params = buildWorkflowListQueryParams(
        new URLSearchParams(
          'scheduledFrom=2026-12-01&scheduledTo=2026-12-01&updatedFrom=2026-12-01&updatedTo=2026-12-01' +
            '&createdFrom=2026-12-01&createdTo=2026-12-01&finishedFrom=2026-12-01&finishedTo=2026-12-01',
        ),
      );

      for (const field of ['scheduled', 'updated', 'created', 'finished']) {
        expect(params.get(`${field}From`)).toBe('2026-12-01T08:00:00.000Z');
        expect(params.get(`${field}To`)).toBe('2026-12-02T07:59:59.999999Z');
      }
    });

    it('follows the local offset across a daylight-saving change', () => {
      vi.stubEnv('TZ', 'America/Los_Angeles');
      const params = buildWorkflowListQueryParams(
        new URLSearchParams('updatedFrom=2026-03-08&updatedTo=2026-03-08'),
      );

      expect(params.get('updatedFrom')).toBe('2026-03-08T08:00:00.000Z');
      expect(params.get('updatedTo')).toBe('2026-03-09T06:59:59.999999Z');
    });

    it('leaves full timestamps and impossible dates for the server to interpret', () => {
      vi.stubEnv('TZ', 'Asia/Kolkata');
      const params = buildWorkflowListQueryParams(
        new URLSearchParams('createdFrom=2026-12-01T00%3A00%3A00Z&createdTo=2026-02-31'),
      );

      expect(params.get('createdFrom')).toBe('2026-12-01T00:00:00Z');
      expect(params.get('createdTo')).toBe('2026-02-31');
    });
  });
});
