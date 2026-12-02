import { z } from "zod";

/** Exactly what the server renders into the boot element. */
export const BootPayloadSchema = z.object({
  page: z.string(),
  apiBase: z.string().default("/api"),
});

export type ServerBootPayload = z.infer<typeof BootPayloadSchema>;

/** Page props: the server boot plus the route data the dashboard shell adds. */
export type BootPayload = ServerBootPayload & {
  features?: Record<string, boolean>;
  initialData?: unknown;
};

export function parseBootPayload(elementId = "moonmind-ui-boot"): ServerBootPayload {
  const el = document.getElementById(elementId);
  if (!el) {
    throw new Error(`Boot element #${elementId} not found`);
  }

  try {
    const rawText = el.textContent;
    if (!rawText || rawText.trim() === "") {
      throw new Error(`Boot element #${elementId} has no content.`);
    }
    const raw = JSON.parse(rawText);
    return BootPayloadSchema.parse(raw);
  } catch (e) {
    console.error("Failed to parse boot payload:", e);
    throw new Error("Invalid boot payload", { cause: e });
  }
}
