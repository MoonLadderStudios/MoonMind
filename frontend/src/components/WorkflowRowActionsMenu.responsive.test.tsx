import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';

import { renderWithClient } from '../utils/test-utils';
import { WorkflowRowActionsMenu } from './WorkflowRowActionsMenu';

describe('WorkflowRowActionsMenu card markup', () => {
  let fetchSpy: MockInstance;

  beforeEach(() => {
    fetchSpy = vi.spyOn(window, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/api/executions/wf-123?source=temporal') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            workflowId: 'wf-123',
            runId: 'run-1',
            title: 'Example workflow',
            state: 'executing',
            actions: { canPause: true, canCancel: true },
          }),
        } as Response);
      }
      return Promise.resolve({ ok: true, json: async () => ({}) } as Response);
    });
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it('keeps the open popover nested inside .queue-card-actions so the mobile rules apply', () => {
    const { container } = renderWithClient(
      <div className="queue-card-actions">
        <WorkflowRowActionsMenu
          workflowId="wf-123"
          apiBase="/api"
          actionsEnabled
          taskEditingEnabled={false}
        />
      </div>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'More actions' }));

    // The mobile media query targets `.queue-card-actions .td-workflow-actions-popover`,
    // so the rendered popover must actually live under that ancestor chain.
    const popover = container.querySelector(
      '.queue-card-actions .workflow-row-actions .td-workflow-actions-popover',
    );
    expect(popover).not.toBeNull();
    expect(popover?.getAttribute('role')).toBe('menu');
  });
});
