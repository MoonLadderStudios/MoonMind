import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { SettingsGear, SettingsNavigation } from './SettingsNavigation';
import { DASHBOARD_DESTINATIONS } from '../lib/dashboardRoutes';

const features = Object.fromEntries(DASHBOARD_DESTINATIONS.map(({ capabilityKey }) => [capabilityKey, true]));
const labels = ['Providers & Secrets', 'Skills', 'Operations', 'Agents', 'Policies', 'Run files'];

describe('Settings navigation', () => {
  it.each([
    ['/settings/providers-secrets', 'Providers & Secrets'], ['/settings/operations', 'Operations'],
    ['/skills/id', 'Skills'], ['/omnigent/agents/coding', 'Agents'],
    ['/omnigent/policies/default', 'Policies'], ['/artifacts/a', 'Run files'], ['/observability/a', 'Run files'],
  ])('keeps the gear active and marks the owning destination on %s', (path, label) => {
    render(<MemoryRouter initialEntries={[path]}><SettingsGear uiInfo={{ features }} /><SettingsNavigation uiInfo={{ features }} /></MemoryRouter>);
    expect(screen.getByRole('link', { name: 'Settings' }).classList.contains('active')).toBe(true);
    const rail = screen.getByRole('navigation', { name: 'Settings navigation' });
    expect(within(rail).getAllByRole('link').map(link => link.textContent)).toEqual(labels);
    expect(within(rail).getByRole('link', { name: label }).getAttribute('aria-current')).toBe('page');
  });
  it('has the same order in the single mobile list', () => {
    render(<MemoryRouter><SettingsNavigation uiInfo={{ features }} mobile /></MemoryRouter>);
    expect(screen.getAllByRole('link').map(link => link.textContent)).toEqual(labels);
    expect(screen.queryByRole('menu')).toBeNull();
  });
  it('excludes unavailable and absent capabilities, including an empty Advanced group', () => {
    render(<MemoryRouter><SettingsGear uiInfo={{ features: { skills: true, artifacts: false } }} /><SettingsNavigation uiInfo={{ features: { skills: true, artifacts: false } }} /></MemoryRouter>);
    expect(screen.getByRole('link', { name: 'Settings' }).getAttribute('href')).toBe('/skills');
    expect(screen.getByRole('link', { name: 'Skills' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Run files' })).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Advanced' })).toBeNull();
  });
  it('shows every destination with an availability note if capabilities failed', () => {
    render(<MemoryRouter><SettingsNavigation uiInfo={null} availabilityUnknown /></MemoryRouter>);
    expect(screen.getAllByRole('link').map(link => link.textContent)).toEqual(labels);
    expect(screen.getByRole('note')).toBeTruthy();
  });
});
