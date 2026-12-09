import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SkillCombobox, type ActionOption } from '../components/SkillCombobox';
import { SchemaCapabilityFields } from './workflow-start';

afterEach(cleanup);

it('gives repeated step schema fields unique ids and associates hints and errors', () => {
  const props = {
    fields: [['summary', { type: 'string', description: 'Describe the outcome' }], ['enabled', { type: 'boolean' }]] as Array<[string, unknown]>,
    detail: { defaults: {}, uiSchema: {} }, values: {},
    errors: { summary: 'Summary is required' }, disabled: false,
    repositoryOptions: [], branchOptions: [], onChange: vi.fn(),
  };
  const { container, getAllByRole } = render(<><SchemaCapabilityFields {...props} /><SchemaCapabilityFields {...props} /></>);
  const inputs = getAllByRole('textbox');
  expect(new Set([...container.querySelectorAll('[id]')].map((el) => el.id)).size).toBe(container.querySelectorAll('[id]').length);
  for (const input of inputs) {
    expect(input.getAttribute('aria-invalid')).toBe('true');
    const descriptions = (input.getAttribute('aria-describedby') ?? '').split(' ').map((id) => document.getElementById(id)?.textContent).join(' ');
    expect(descriptions).toContain('Summary is required');
    expect(descriptions).toContain('Describe the outcome');
    expect(container.querySelector(`label[for="${input.id}"]`)).toBeTruthy();
  }
});

it('keeps repeated step Action pickers uniquely identified and announces options with their kind', () => {
  const options: ActionOption[] = [
    { key: 'custom', kind: 'custom', id: '', label: 'Custom instructions', description: 'Run the instructions you write.' },
    { key: 'skill:jira', kind: 'skill', id: 'jira', label: 'Jira', badges: ['Skill'] },
    { key: 'preset:jira', kind: 'preset', id: 'jira', label: 'Jira Delivery', description: 'Implement a Jira issue.', badges: ['Preset', 'Batch'] },
  ];
  const { container } = render(<>
    <SkillCombobox inputId="step-a-action" value="custom" options={options} onChange={vi.fn()} ariaLabel="Step 1 action" />
    <SkillCombobox inputId="step-b-action" value="preset:jira" options={options} onChange={vi.fn()} ariaLabel="Step 2 action" />
  </>);
  const pickers = [screen.getByRole('combobox', { name: 'Step 1 action' }), screen.getByRole('combobox', { name: 'Step 2 action' })];
  expect(pickers[1]).toHaveProperty('value', 'Jira Delivery');
  for (const picker of pickers) fireEvent.keyDown(picker, { key: 'ArrowDown' });

  expect(new Set([...container.querySelectorAll('[id]')].map((el) => el.id)).size).toBe(container.querySelectorAll('[id]').length);
  for (const [index, picker] of pickers.entries()) {
    const listbox = document.getElementById(picker.getAttribute('aria-controls') ?? '')!;
    expect(listbox.getAttribute('role')).toBe('listbox');
    // Opening starts on the committed entry, so the active option is the selected one.
    const active = document.getElementById(picker.getAttribute('aria-activedescendant') ?? '')!;
    expect(listbox.contains(active)).toBe(true);
    expect(active.getAttribute('aria-selected')).toBe('true');
    expect(active.getAttribute('aria-label')).toBe(index === 0 ? 'Custom instructions' : 'Jira Delivery, Preset, Batch');
    const preset = within(listbox).getByRole('option', { name: 'Jira Delivery, Preset, Batch' });
    expect(document.getElementById(preset.getAttribute('aria-describedby') ?? '')?.textContent).toBe('Implement a Jira issue.');
    expect(within(listbox).getByRole('option', { name: 'Jira, Skill' })).toBeTruthy();
  }
});
