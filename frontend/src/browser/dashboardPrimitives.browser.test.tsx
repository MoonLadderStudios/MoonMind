import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render } from '@testing-library/react';

import { StatusIcon } from '../utils/statusIcons';
import '../styles/dashboard.css';

// Layout outcomes of small shared dashboard primitives, measured in a real
// engine rather than read from the stylesheet text.

afterEach(cleanup);

describe('dashboard layout primitives', () => {
  it('bounds a checkbox label hit area to its control and text', () => {
    const { getByRole } = render(
      <div style={{ width: '40rem' }}>
        <label className="checkbox"><input type="checkbox" />Running</label>
      </div>,
    );
    const checkbox = getByRole('checkbox', { name: 'Running' });
    const label = checkbox.closest('label')!;
    const range = document.createRange();
    range.selectNodeContents(label);
    const content = range.getBoundingClientRect();
    const box = label.getBoundingClientRect();
    // Clicking empty space beside the text must not toggle the filter.
    expect(box.width).toBeLessThan(label.parentElement!.getBoundingClientRect().width / 2);
    expect(box.right).toBeLessThanOrEqual(content.right + 1);
  });

  it('lets a step timeline icon mostly fill its status circle', () => {
    const { container } = render(<StatusIcon status="executing" domain="step" className="step-tl-icon" title="Running" />);
    const circle = container.querySelector<HTMLElement>('.step-tl-icon')!;
    const glyph = circle.querySelector('svg')!;
    const circleBox = circle.getBoundingClientRect();
    const glyphBox = glyph.getBoundingClientRect();
    expect(circleBox.width).toBeGreaterThan(0);
    expect(Math.abs(circleBox.width - circleBox.height)).toBeLessThan(1);
    expect(glyphBox.width).toBeGreaterThanOrEqual(circleBox.width * 0.7);
    expect(glyphBox.left).toBeGreaterThanOrEqual(circleBox.left - 1);
    expect(glyphBox.right).toBeLessThanOrEqual(circleBox.right + 1);
  });
});
