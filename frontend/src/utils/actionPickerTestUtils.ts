import { fireEvent, waitFor, within } from "@testing-library/react";

/** The step's Action combobox ("Step N action"). */
export function actionCombobox(step: HTMLElement): HTMLInputElement {
  return within(step).getByRole("combobox", {
    name: /^Step \d+ action$/,
  }) as HTMLInputElement;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Opens the step's Action list and picks the entry. A string matches the
 * entry label followed by its kind badge, so `"Jira", "preset"` never picks a
 * Skill named Jira.
 */
export async function chooseAction(
  step: HTMLElement,
  label: string,
  kind?: "skill" | "preset",
): Promise<HTMLInputElement> {
  const input = actionCombobox(step);
  fireEvent.pointerDown(input);
  const badge = kind === "skill" ? "Skill" : kind === "preset" ? "Preset" : "";
  const name = badge
    ? new RegExp(`^${escapeRegExp(label)}, ${badge}(, |$)`)
    : new RegExp(`^${escapeRegExp(label)}(, |$)`);
  const option = await within(step).findByRole("option", { name });
  fireEvent.pointerDown(option);
  return input;
}

export function chooseSkillAction(step: HTMLElement, label: string) {
  return chooseAction(step, label, "skill");
}

export function choosePresetAction(step: HTMLElement, title: string) {
  return chooseAction(step, title, "preset");
}

export function chooseCustomInstructions(step: HTMLElement) {
  return chooseAction(step, "Custom instructions");
}

/** Picks the entry with this kind-qualified key, such as `preset:jira`. */
export async function chooseActionKey(
  step: HTMLElement,
  key: string,
): Promise<HTMLInputElement> {
  const input = actionCombobox(step);
  fireEvent.pointerDown(input);
  const option = await waitFor(() => {
    const match = within(step)
      .getAllByRole("option")
      .find((candidate) => candidate.getAttribute("data-action-key") === key);
    if (!match) {
      throw new Error(`Action ${key} is not listed.`);
    }
    return match;
  });
  fireEvent.pointerDown(option);
  return input;
}
