// Test fixture: single-Tool presets. Raw Tools are not Action picker entries,
// so a test that needs a Tool step selects one of these presets and applies it,
// the supported way to reach a Tool from Create.

export function toolPresetSlug(toolId: string): string {
  return `tool--${toolId}`;
}

function toolPresetSummary(toolId: string) {
  return {
    slug: toolPresetSlug(toolId),
    title: toolId,
    description: `Run ${toolId}.`,
    tags: [],
    inputs: [],
  };
}

/**
 * The preset catalog, detail, or expansion body for a URL, or undefined when
 * the URL is not one of these presets. The picker lists each preset as
 * `"<toolId>, Preset"`.
 */
export function toolPresetReply(url: string, toolIds: readonly string[]): unknown {
  if (url === "/api/presets") {
    return { items: toolIds.map(toolPresetSummary) };
  }
  const match = /^\/api\/presets\/tool--([^:]+)(:expand)?$/.exec(url);
  const toolId = match?.[1];
  if (!toolId || !toolIds.includes(toolId)) {
    return undefined;
  }
  const step = {
    id: `tpl:${toolPresetSlug(toolId)}:01`,
    title: toolId,
    instructions: `Run ${toolId}.`,
    type: "tool",
    tool: { id: toolId, inputs: {} },
  };
  if (!match[2]) {
    return { ...toolPresetSummary(toolId), steps: [{ title: toolId, type: "tool", tool: { id: toolId } }] };
  }
  return {
    steps: [step],
    appliedTemplate: {
      slug: toolPresetSlug(toolId),
      inputs: {},
      stepIds: [step.id],
      appliedAt: "2026-12-09T00:00:00+00:00",
    },
    warnings: [],
  };
}
