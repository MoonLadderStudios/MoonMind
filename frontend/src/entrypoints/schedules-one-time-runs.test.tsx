import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { renderWithClient } from '../utils/test-utils';
import { SchedulesPage } from './schedules';

const payload = { page: 'schedules', apiBase: '/api', initialData: {} };
const row = (workflowId: string, title: string, scheduledFor: string, canCancel = true, waitingReason?: string) => ({
  workflowId, title, scheduledFor, canCancel, waitingReason, state: 'scheduled',
  detailHref: `/workflows/${workflowId}`,
});
const early = row('mm:early', 'Early paused', '2027-01-02T12:00:00Z', true, 'operator_paused');
const late = row('mm:late', 'Late locked', '2027-01-02T18:00:00Z', false);
const recurring = { id: 'recurring-1', version: 1, name: 'Recurring job', enabled: true, cron: '0 9 * * *', timezone: 'UTC' };
const json = (body: unknown) => ({ ok: true, json: async () => body } as Response);

describe('One-time runs on Schedules', () => {
  beforeEach(() => window.history.pushState({}, '', '/schedules'));
  afterEach(() => vi.restoreAllMocks());

  it('reads all pages, sorts soonest first, marks pause and respects cancel permission', async () => {
    let canceled = false;
    const calls: string[] = [];
    const spy = vi.spyOn(window, 'fetch').mockImplementation(async (input, init) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname.endsWith('/cancel')) {
        calls.push(url.pathname);
        expect(init?.method).toBe('POST');
        expect(JSON.parse(String(init?.body))).toEqual({ action: 'cancel', graceful: true });
        canceled = true;
        return json({ state: 'canceled' });
      }
      if (url.pathname === '/api/executions') {
        expect(url.searchParams.get('stateIn')).toBe('scheduled');
        expect(url.searchParams.get('excludeScheduleRuns')).toBe('true');
        if (url.searchParams.get('nextPageToken') === 'later') {
          return json({ items: canceled ? [] : [early], nextPageToken: null });
        }
        return json({ items: [late], nextPageToken: 'later' });
      }
      if (url.pathname === '/api/recurring-workflows') return json({ items: [recurring] });
      throw new Error(`Unexpected fetch ${url}`);
    });

    renderWithClient(<SchedulesPage payload={payload} />);
    expect(await screen.findByText('Recurring job')).toBeTruthy();
    const group = await screen.findByRole('region', { name: 'One-time runs' });
    const rows = within(group).getAllByRole('listitem');
    expect(rows[0]?.textContent).toContain('Early paused');
    expect(rows[0]?.textContent).toContain('Paused');
    expect(rows[1]?.textContent).toContain('Late locked');
    expect(within(group).getByRole('link', { name: 'Early paused' }).getAttribute('href')).toBe('/workflows/mm:early');
    expect((within(group).getByRole('button', { name: 'Cancel Late locked' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(within(group).getByRole('button', { name: 'Cancel Early paused' }));
    expect(calls).toHaveLength(0);
    const modal = screen.getByRole('dialog', { name: 'Cancel workflow?' });
    fireEvent.click(within(modal).getByRole('button', { name: 'Cancel workflow' }));
    await waitFor(() => expect(screen.queryByText('Early paused')).toBeNull());
    expect(calls).toEqual(['/api/executions/mm%3Aearly/cancel']);
    expect(screen.getByText('Late locked')).toBeTruthy();
    expect(spy.mock.calls.some(([url]) => String(url).includes('nextPageToken=later'))).toBe(true);
  });

  it('leaves recurring schedules usable after the one-time request fails, then retries independently', async () => {
    let failed = true;
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === '/api/executions') {
        if (failed) throw new Error('offline');
        return json({ items: [early] });
      }
      if (url.pathname === '/api/recurring-workflows') return json({ items: [recurring] });
      throw new Error('unexpected');
    });
    renderWithClient(<SchedulesPage payload={payload} />);
    expect(await screen.findByText('Recurring job')).toBeTruthy();
    const alert = await screen.findByText(/One-time runs unavailable/);
    failed = false;
    fireEvent.click(within(alert).getByRole('button', {name:'Retry'}));
    expect(await screen.findByText('Early paused')).toBeTruthy();
  });

  it('omits the group entirely with no pending runs', async () => {
    vi.spyOn(window, 'fetch').mockImplementation(async (input) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === '/api/executions') return json({ items: [] });
      if (url.pathname === '/api/recurring-workflows') return json({ items: [recurring] });
      throw new Error('unexpected');
    });
    renderWithClient(<SchedulesPage payload={payload} />);
    expect(await screen.findByText('Recurring job')).toBeTruthy();
    expect(screen.queryByRole('region', {name:'One-time runs'})).toBeNull();
    expect(screen.queryByRole('heading', {name:'Recurring schedules', level:2})).toBeNull();
  });
});
