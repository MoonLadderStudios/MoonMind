import { act, fireEvent, screen } from '@testing-library/react';
import { assessmentPresetJourneyCases } from '../utils/assessmentPresetJourneyCases';

// Exercise the same Create state/admission boundary locally. Native keyboard,
// focus and navigation behavior is covered separately by the browser entrypoint.
assessmentPresetJourneyCases({
  // A real click starts with pointerdown, which the Action picker's options use.
  click: async (element) => { await act(async () => { fireEvent.pointerDown(element); fireEvent.click(element); }); },
  fill: async (element, value) => { await act(async () => { fireEvent.change(element, { target: { value } }); }); },
}, { viewport: async () => {} }, async () => {
  await act(async () => { fireEvent.click(screen.getByRole('link', { name: /^Create$/ })); });
});
