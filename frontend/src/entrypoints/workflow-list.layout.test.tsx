import { beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { screen, within } from '@testing-library/react';

import { BootPayload } from '../boot/parseBootPayload';
import { renderWithClient } from '../utils/test-utils';
import { WorkflowListPage } from './workflow-list';

describe('Workflows Entrypoint layout', () => {
  const mockPayload: BootPayload = {
    page: 'workflow-list',
    apiBase: '/api',
  };

  let fetchSpy: MockInstance;

  beforeEach(() => {
    // These assertions cover the desktop table; the list mounts only the
    // layout for the current viewport, and jsdom has no matchMedia.
    vi.unstubAllGlobals();
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: true,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }));
    window.localStorage.clear();
    window.history.pushState({}, 'Test', '/workflows');
    fetchSpy = vi.spyOn(window, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            taskId: 'task-123',
            source: 'temporal',
            title: 'Example task',
            status: 'completed',
            state: 'succeeded',
            rawState: 'succeeded',
            startedAt: '2026-03-28T00:00:01Z',
            createdAt: '2026-03-28T00:00:00Z',
          },
        ],
      }),
    } as Response);
  });

  it('renders pagination controls in the table footer', async () => {
    fetchSpy.mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            taskId: 'task-123',
            source: 'temporal',
            title: 'Example task',
            status: 'completed',
            state: 'succeeded',
            rawState: 'succeeded',
            createdAt: '2026-03-28T00:00:00Z',
          },
        ],
        nextPageToken: 'next-token',
        count: 21,
      }),
    } as Response);

    renderWithClient(<WorkflowListPage payload={mockPayload} />);

    expect(await screen.findByText('1 - 1')).toBeTruthy();
    expect(screen.getByText('21 total entries')).toBeTruthy();
    const footer = document.querySelector('.workflow-list-results-footer');
    const liveBlock = footer?.querySelector('.workflow-list-footer-live');
    const paginationBlock = footer?.querySelector('.workflow-list-footer-pagination');
    const paginationSummary = footer?.querySelector('.workflow-list-footer-page-summary');
    expect(liveBlock?.querySelector('input[type="checkbox"]')).toBeNull();
    expect(liveBlock?.textContent).not.toMatch(/Live updates enabled\. Polling every \d+s/);
    expect(paginationBlock?.contains(screen.getByLabelText('Show'))).toBe(true);
    expect(paginationSummary?.textContent).toContain('1 - 1');
    expect(paginationSummary?.textContent).toContain('21 total entries');
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Next page' })).toBeTruthy();
  });

  it('uses the data slab composition without a duplicate Workflows header title', async () => {
    renderWithClient(<WorkflowListPage payload={mockPayload} />);

    await screen.findAllByText('Example task');

    const noticesDeck = document.querySelector<HTMLElement>('.workflow-list-notices-deck');
    const dataSlab = document.querySelector<HTMLElement>('.workflow-list-data-slab.panel--data');
    const resultsHeader = dataSlab?.querySelector<HTMLElement>('.workflow-list-results-header');
    const tableWrapper = dataSlab?.querySelector<HTMLElement>('.queue-table-wrapper[data-layout="table"]');
    const tableHead = tableWrapper?.querySelector<HTMLElement>('thead');

    expect(noticesDeck).toBeNull();
    expect(document.querySelector('.page-header')).toBeNull();
    expect(resultsHeader?.querySelector('.workflow-list-filter-trigger')).toBeTruthy();
    expect(resultsHeader?.querySelector('.page-title')).toBeNull();
    expect(resultsHeader?.textContent).not.toContain('Workflows');
    expect(tableHead?.textContent).toContain('Workflow');
    expect(screen.queryByRole('button', { name: /^Kind\./i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Workflow Type\./i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Entry\./i })).toBeNull();

    expect(dataSlab?.querySelector('.workflow-list-results-footer')?.textContent).not.toMatch(
      /Live updates enabled\. Polling every \d+s/,
    );
    expect(screen.queryByText('Showing all task executions.')).toBeNull();
    expect(dataSlab).toBeTruthy();
    expect(dataSlab?.querySelector('.workflow-list-results-footer')).toBeTruthy();
    const pageSizeSelect = screen.getByLabelText('Show');
    const pageSizeLabel = pageSizeSelect.closest('label');
    expect(pageSizeLabel?.classList.contains('queue-page-size-selector')).toBe(true);
    expect(pageSizeLabel?.classList.contains('queue-inline-filter')).toBe(false);
    expect(tableWrapper).toBeTruthy();
  });

  it('keeps the workflow list surfaces to one data slab without an empty notices deck', async () => {
    renderWithClient(
      <section className="panel" aria-live="polite">
        <WorkflowListPage payload={mockPayload} />
      </section>,
    );

    await screen.findAllByText('Example task');

    const noticesDecks = document.querySelectorAll<HTMLElement>('.workflow-list-notices-deck');
    const dataSlabs = document.querySelectorAll<HTMLElement>('.workflow-list-data-slab.panel--data');

    expect(noticesDecks).toHaveLength(0);
    expect(dataSlabs).toHaveLength(1);

    const dataSlab = dataSlabs[0] as HTMLElement;
    const tableWrapper = dataSlab.querySelector<HTMLElement>('.queue-table-wrapper[data-layout="table"]');

    expect(tableWrapper).toBeTruthy();
  });

  it('renders mobile task cards with their fields and no ID row', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }));
    renderWithClient(<WorkflowListPage payload={mockPayload} />);

    const titleLinks = await screen.findAllByRole('link', { name: 'Example task' });
    const card = titleLinks.map((link) => link.closest<HTMLElement>('.queue-card')).find(Boolean) ?? null;
    const fields = card?.querySelector<HTMLElement>('.queue-card-fields');
    const fieldValue = fields?.querySelector<HTMLElement>('dd');

    expect(card).not.toBeNull();
    expect(fields).not.toBeNull();
    expect(fieldValue).not.toBeNull();
    expect(within(card as HTMLElement).queryByText('ID')).toBeNull();
  });
});
