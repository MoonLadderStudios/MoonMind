import { afterEach, describe, expect, it } from 'vitest';
import { commands, page } from 'vitest/browser';
import { cleanup, render } from '@testing-library/react';

import {
  LoadingPlaceholder,
  type LoadingPlaceholderVariant,
} from '../components/dashboard/LoadingPlaceholder';
import '../styles/dashboard.css';

declare module 'vitest/browser' {
  interface BrowserCommands {
    emulateReducedMotion: (reducedMotion: 'reduce' | 'no-preference' | null) => Promise<void>;
  }
}

const variants: LoadingPlaceholderVariant[] = [
  'list', 'detail', 'settings', 'catalog', 'table', 'compact-controls', 'form-controls', 'metric-strip', 'operations',
];

afterEach(async () => {
  cleanup();
  await commands.emulateReducedMotion(null);
  await page.viewport(1280, 800);
});

describe('loading placeholders', () => {
  it.each(variants)('keeps the %s placeholder inside a 320px viewport', async (variant) => {
    await page.viewport(320, 640);
    const { getByRole } = render(
      <LoadingPlaceholder surface="workflow-list" region="results" variant={variant} density="compact" />,
    );
    const placeholder = getByRole('status');
    expect(placeholder.getBoundingClientRect().right).toBeLessThanOrEqual(window.innerWidth);
    expect(placeholder.scrollWidth).toBeLessThanOrEqual(placeholder.clientWidth + 1);
    for (const block of placeholder.querySelectorAll<HTMLElement>('.loading-placeholder__block')) {
      expect(block.getBoundingClientRect().right).toBeLessThanOrEqual(placeholder.getBoundingClientRect().right + 1);
    }
    expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(window.innerWidth);
  });

  it('holds the placeholder blocks still when reduced motion is requested', async () => {
    await commands.emulateReducedMotion('reduce');
    const { getByRole } = render(<LoadingPlaceholder surface="workflow-detail" region="details" variant="detail" />);
    const blocks = getByRole('status').querySelectorAll<HTMLElement>('.loading-placeholder__block');
    expect(blocks.length).toBeGreaterThan(0);
    for (const block of blocks) {
      expect(getComputedStyle(block).animationName).toBe('none');
    }
  });
});
