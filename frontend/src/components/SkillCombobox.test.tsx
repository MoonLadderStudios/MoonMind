import { useState } from "react";
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";

import { act, fireEvent, render, screen, waitFor, within } from "../utils/test-utils";
import { SkillCombobox, type ActionOption } from "./SkillCombobox";

const CUSTOM: ActionOption = {
  key: "custom",
  kind: "custom",
  id: "",
  label: "Custom instructions",
  description: "Run the instructions you write.",
};
const OPTIONS: ActionOption[] = [
  CUSTOM,
  {
    key: "skill:jira",
    kind: "skill",
    id: "jira",
    label: "jira",
    description: "Answer questions about a Jira issue.",
    badges: ["Skill"],
  },
  {
    key: "preset:jira",
    kind: "preset",
    id: "jira",
    label: "Jira Delivery",
    description: "Implement a Jira issue and open a pull request.",
    badges: ["Preset", "Batch"],
  },
  {
    key: "skill:pr-resolver",
    kind: "skill",
    id: "pr-resolver",
    label: "PR Resolver",
    description: "Resolve pull request review feedback.",
    badges: ["Skill"],
  },
];

function Harness({
  initialValue = "custom",
  options = OPTIONS,
  selectedOption,
  statusMessage,
  onPick = () => undefined,
}: {
  initialValue?: string;
  options?: ActionOption[];
  selectedOption?: ActionOption;
  statusMessage?: string;
  onPick?: (option: ActionOption) => void;
}): ReactElement {
  const [value, setValue] = useState(initialValue);
  return (
    <form onSubmit={(event) => event.preventDefault()}>
      <SkillCombobox
        value={value}
        selectedOption={selectedOption}
        options={options}
        statusMessage={statusMessage}
        onChange={(option) => {
          onPick(option);
          setValue(option.key);
        }}
        placeholder="Choose an action"
        dataStepIndex="0"
        ariaLabel="Step 1 action"
      />
      <button type="button">Elsewhere</button>
    </form>
  );
}

function HarnessWithLinkedDescription(): ReactElement {
  const [value, setValue] = useState("skill:pr-resolver");
  return (
    <div className="stack segmented-control-panel">
      <div className="field">
        <SkillCombobox
          value={value}
          options={OPTIONS}
          onChange={(option) => setValue(option.key)}
          dataStepIndex="0"
          ariaLabel="Step 1 action"
        />
      </div>
      <div className="notice small" data-testid="skill-schema-fallback-0">
        <strong>pr-resolver</strong>
        <span>: Resolves pull request review feedback.</span>
        <span> This Skill does not publish structured input fields.</span>
      </div>
    </div>
  );
}

const combobox = () =>
  screen.getByRole("combobox", { name: "Step 1 action" }) as HTMLInputElement;
const openList = () => {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Show actions" }));
  return screen.getByRole("listbox", { name: "Step 1 action" });
};

describe("SkillCombobox Action picker", () => {
  it("shows Custom instructions as a placeholder with the default action selected", () => {
    render(<Harness />);

    expect(combobox().value).toBe("");
    expect(combobox().placeholder).toBe("Custom instructions");
    expect(combobox().getAttribute("data-step-field")).toBe("action");
    expect(combobox().getAttribute("data-step-index")).toBe("0");
    expect(combobox().getAttribute("data-action-key")).toBe("custom");
  });

  it("lists every entry once with labels, kind badges, and descriptions", () => {
    render(<Harness />);

    const options = within(openList()).getAllByRole("option");
    expect(options.map((node) => node.getAttribute("data-action-key"))).toEqual([
      "custom",
      "skill:jira",
      "preset:jira",
      "skill:pr-resolver",
    ]);
    const preset = screen.getByRole("option", { name: "Jira Delivery, Preset, Batch" });
    expect(preset.textContent).toContain("Implement a Jira issue and open a pull request.");
    expect(screen.getByRole("option", { name: "Custom instructions" }).getAttribute("aria-selected")).toBe("true");
  });

  it("keeps a Skill and a Preset with the same id distinct", () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);

    openList();
    fireEvent.pointerDown(screen.getByRole("option", { name: "Jira Delivery, Preset, Batch" }));
    expect(onPick).toHaveBeenLastCalledWith(expect.objectContaining({ key: "preset:jira", kind: "preset" }));
    expect(combobox().value).toBe("Jira Delivery");

    openList();
    expect(screen.getByRole("option", { name: "Jira Delivery, Preset, Batch" }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("option", { name: "jira, Skill" }).getAttribute("aria-selected")).toBe("false");
    fireEvent.pointerDown(screen.getByRole("option", { name: "jira, Skill" }));
    expect(onPick).toHaveBeenLastCalledWith(expect.objectContaining({ key: "skill:jira", kind: "skill" }));
    expect(combobox().getAttribute("data-action-key")).toBe("skill:jira");
  });

  it("searches label, identifier, and description without changing the selection", () => {
    const onPick = vi.fn();
    render(<Harness initialValue="skill:pr-resolver" onPick={onPick} />);

    fireEvent.change(combobox(), { target: { value: "pull request" } });
    const byDescription = within(screen.getByRole("listbox")).getAllByRole("option");
    expect(byDescription.map((node) => node.getAttribute("data-action-key"))).toEqual([
      "preset:jira",
      "skill:pr-resolver",
    ]);
    fireEvent.change(combobox(), { target: { value: "pr-res" } });
    expect(within(screen.getByRole("listbox")).getAllByRole("option")).toHaveLength(1);
    expect(onPick).not.toHaveBeenCalled();
    expect(combobox().getAttribute("data-action-key")).toBe("skill:pr-resolver");

    fireEvent.keyDown(combobox(), { key: "Escape" });
    expect(combobox().value).toBe("PR Resolver");
    expect(screen.queryByRole("listbox")).toBeNull();

    fireEvent.change(combobox(), { target: { value: "jira" } });
    fireEvent.blur(combobox());
    expect(combobox().value).toBe("PR Resolver");
    expect(onPick).not.toHaveBeenCalled();
  });

  it("supports arrow, Home, End, Enter, and Escape keys with focus kept on the input", () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);
    const input = combobox();
    input.focus();

    fireEvent.keyDown(input, { key: "ArrowDown" });
    const listbox = screen.getByRole("listbox");
    expect(input.getAttribute("aria-expanded")).toBe("true");
    expect(input.getAttribute("aria-controls")).toBe(listbox.id);
    const active = () => document.getElementById(input.getAttribute("aria-activedescendant") || "");
    expect(active()?.getAttribute("data-action-key")).toBe("custom");

    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(active()?.getAttribute("data-action-key")).toBe("skill:jira");
    fireEvent.keyDown(input, { key: "End" });
    expect(active()?.getAttribute("data-action-key")).toBe("skill:pr-resolver");
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(active()?.getAttribute("data-action-key")).toBe("custom");
    fireEvent.keyDown(input, { key: "ArrowUp" });
    expect(active()?.getAttribute("data-action-key")).toBe("skill:pr-resolver");
    fireEvent.keyDown(input, { key: "Home" });
    expect(active()?.getAttribute("data-action-key")).toBe("custom");
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "ArrowDown" });

    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    act(() => {
      input.dispatchEvent(enter);
    });
    expect(enter.defaultPrevented).toBe(true);
    expect(onPick).toHaveBeenLastCalledWith(expect.objectContaining({ key: "preset:jira" }));
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe("Jira Delivery");

    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(active()?.getAttribute("data-action-key")).toBe("preset:jira");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(input.getAttribute("aria-expanded")).toBe("false");
  });

  it("picks the first match with Enter after typing a search", () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);

    fireEvent.change(combobox(), { target: { value: "resolver" } });
    fireEvent.keyDown(combobox(), { key: "Enter" });

    expect(onPick).toHaveBeenCalledWith(expect.objectContaining({ key: "skill:pr-resolver" }));
  });

  it("explains empty searches and catalog status without clearing the selection", () => {
    render(<Harness initialValue="skill:jira" statusMessage="Loading presets..." />);

    fireEvent.change(combobox(), { target: { value: "nothing like this" } });

    expect(screen.queryByRole("listbox")).toBeNull();
    expect(screen.getByText("No actions match this search.")).toBeTruthy();
    expect(screen.getByText("Loading presets...")).toBeTruthy();
    fireEvent.keyDown(combobox(), { key: "Escape" });
    expect(combobox().value).toBe("jira");
  });

  it("keeps showing a committed entry that is missing from the options", () => {
    render(
      <Harness
        initialValue="skill:retired"
        selectedOption={{
          key: "skill:retired",
          kind: "skill",
          id: "retired",
          label: "retired",
          badges: ["Skill", "Unavailable"],
        }}
      />,
    );

    expect(combobox().value).toBe("retired");
    openList();
    expect(
      screen.getAllByRole("option").some((option) => option.getAttribute("aria-selected") === "true"),
    ).toBe(false);
  });

  it("opens the dropdown when the input is tapped", () => {
    render(<Harness />);

    fireEvent.pointerDown(combobox());
    fireEvent.focus(combobox());

    expect(screen.getByRole("listbox")).toBeTruthy();
  });

  it("keeps linked skill descriptions hidden until the info button is hovered", async () => {
    render(<HarnessWithLinkedDescription />);

    const description = screen.getByTestId("skill-schema-fallback-0") as HTMLElement;
    await waitFor(() => expect(description.hidden).toBe(true));

    const toggle = screen.getByRole("button", { name: "Skill description" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    fireEvent.mouseEnter(toggle);

    expect(description.hidden).toBe(false);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");

    fireEvent.mouseLeave(toggle);

    expect(description.hidden).toBe(true);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    fireEvent.focus(toggle);

    expect(description.hidden).toBe(false);

    fireEvent.keyDown(toggle, { key: "Escape" });

    expect(description.hidden).toBe(true);
  });

  it("does not recreate the linked description observer while hovering or typing", async () => {
    const OriginalMutationObserver = globalThis.MutationObserver;
    const observe = vi.fn();
    const disconnect = vi.fn();
    const mutationObserver = vi.fn(function MutationObserver() {
      return { disconnect, observe };
    });
    vi.stubGlobal("MutationObserver", mutationObserver);

    try {
      render(<HarnessWithLinkedDescription />);

      const description = screen.getByTestId("skill-schema-fallback-0") as HTMLElement;
      await waitFor(() => expect(description.hidden).toBe(true));

      const toggle = screen.getByRole("button", { name: "Skill description" });
      expect(
        toggle.parentElement?.classList.contains(
          "skill-combobox-input-row--with-description",
        ),
      ).toBe(true);
      const observerCountAfterRender = mutationObserver.mock.calls.length;
      const disconnectCountAfterRender = disconnect.mock.calls.length;

      fireEvent.mouseEnter(toggle);
      fireEvent.change(screen.getByRole("combobox", { name: "Step 1 action" }), {
        target: { value: "moon" },
      });

      expect(mutationObserver).toHaveBeenCalledTimes(observerCountAfterRender);
      expect(disconnect).toHaveBeenCalledTimes(disconnectCountAfterRender);
    } finally {
      vi.stubGlobal("MutationObserver", OriginalMutationObserver);
    }
  });
});
