// SPDX-License-Identifier: MPL-2.0
/**
 * Composite spec helpers (card P2.2) — PURE functions, no React.
 *
 * Mirrors the backend contract in `platform/backend/services/spec_components.py`:
 *   * A parsed spec may carry `components[]` where each entry is
 *     `{id, tool, resources? | intent + targets}`.
 *   * COMPOSITE means >=1 `opentofu` component AND >=1 CM component
 *     (`ansible|chef|puppet`). A normalized legacy spec carries
 *     `components:[{id:"infra",tool:"opentofu"}]` — the mere presence of
 *     `components[]` is NOT composite.
 *   * The primary CM tool is the FIRST CM component's tool
 *     (`resolve_cm_tool` semantics).
 *
 * Everything here is defensive: junk payloads, missing keys and non-dict
 * components are tolerated, never thrown.
 */

/** Tools a component may declare (mirror of backend COMPONENT_TOOLS). */
export type SpecComponentTool = 'opentofu' | 'ansible' | 'chef' | 'puppet';

/** Configuration-management subset (mirror of backend CM_TOOLS). */
export type SpecCmTool = Exclude<SpecComponentTool, 'opentofu'>;

const CM_TOOLS: readonly string[] = ['ansible', 'chef', 'puppet'];

/** One entry of a composite spec's `components[]` projection. */
export interface SpecComponent {
  id: string;
  tool: SpecComponentTool;
  /** OpenTofu components project their resource list. */
  resources?: unknown[];
  /** CM components state what they converge. */
  intent?: unknown;
  /** CM components bind to infra via selector key/value pairs. */
  targets?: Record<string, unknown>;
}

/** A defensively parsed spec payload. */
export type ParsedSpec = Record<string, unknown> & { components?: unknown };

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/**
 * Parse a string-or-object spec payload defensively; `null` means "cannot
 * summarize". Semantics identical to the historical InlineReviewPanel parser:
 * strings are JSON-parsed when possible, objects pass through, anything else
 * (including parse failures) yields null plus a raw text rendering.
 */
export const parseSpecObject = (input: unknown): ParsedSpec | null => {
  try {
    if (typeof input === 'string') {
      const trimmed = input.trim();
      if (!trimmed) return null;
      const parsedJson: unknown = JSON.parse(trimmed);
      return isPlainObject(parsedJson) ? (parsedJson as ParsedSpec) : null;
    }
    if (isPlainObject(input)) return input as ParsedSpec;
    return null;
  } catch {
    return null;
  }
};

/** Same tolerance as {@link parseSpecObject}, PLUS the pretty raw text the review UI needs. */
export const parseSpecPayload = (
  input: unknown
): { parsed: ParsedSpec | null; rawText: string } => {
  try {
    if (typeof input === 'string') {
      const trimmed = input.trim();
      if (!trimmed) return { parsed: null, rawText: input };
      const parsedJson: unknown = JSON.parse(trimmed);
      return isPlainObject(parsedJson)
        ? { parsed: parsedJson as ParsedSpec, rawText: JSON.stringify(parsedJson, null, 2) }
        : { parsed: null, rawText: trimmed };
    }
    if (isPlainObject(input)) {
      return { parsed: input as ParsedSpec, rawText: JSON.stringify(input, null, 2) };
    }
    return { parsed: null, rawText: String(input ?? '') };
  } catch {
    return { parsed: null, rawText: typeof input === 'string' ? input : JSON.stringify(input, null, 2) };
  }
};

/** Coerce one raw `components[]` entry into a SpecComponent, or null when unusable. */
const asComponent = (entry: unknown): SpecComponent | null => {
  if (!isPlainObject(entry)) return null;
  const tool = entry.tool;
  if (tool !== 'opentofu' && !CM_TOOLS.includes(String(tool))) return null;
  const rawId = entry.id;
  const id = typeof rawId === 'string' && rawId.trim() ? rawId : '';
  return {
    id,
    tool: tool as SpecComponentTool,
    ...(Array.isArray(entry.resources) ? { resources: entry.resources } : {}),
    ...('intent' in entry ? { intent: entry.intent } : {}),
    ...(isPlainObject(entry.targets) ? { targets: entry.targets as Record<string, unknown> } : {}),
  };
};

/** Read the usable component list from a parsed spec (junk-tolerant). */
const usableComponents = (parsed: ParsedSpec | null | undefined): SpecComponent[] => {
  if (!parsed || !Array.isArray(parsed.components)) return [];
  const out: SpecComponent[] = [];
  for (const entry of parsed.components) {
    const comp = asComponent(entry);
    if (comp) out.push(comp);
  }
  return out;
};

/**
 * True iff the spec spans BOTH tool classes (>=1 opentofu AND >=1 CM component).
 * Frontend mirror of backend `is_composite_spec` — legacy flat specs
 * (opentofu-only after normalization) and junk payloads are NOT composite.
 */
export const isCompositeSpec = (parsed: ParsedSpec | null | undefined): boolean => {
  const components = usableComponents(parsed);
  return (
    components.some((comp) => comp.tool === 'opentofu') &&
    components.some((comp) => CM_TOOLS.includes(comp.tool))
  );
};

/** Split the usable components into the infra (opentofu) and CM lanes. */
export const splitComponents = (
  parsed: ParsedSpec | null | undefined
): { infra: SpecComponent[]; cm: SpecComponent[] } => {
  const components = usableComponents(parsed);
  const infra = components.filter((comp) => comp.tool === 'opentofu');
  const cm = components.filter((comp) => CM_TOOLS.includes(comp.tool));
  return { infra, cm };
};

/** The FIRST CM component's tool (backend `resolve_cm_tool` primary semantics). */
export const primaryCmTool = (parsed: ParsedSpec | null | undefined): SpecCmTool | null => {
  const first = usableComponents(parsed).find((comp) => CM_TOOLS.includes(comp.tool));
  return first ? (first.tool as SpecCmTool) : null;
};

const compositeSpecHelpers = {
  parseSpecObject,
  parseSpecPayload,
  isCompositeSpec,
  splitComponents,
  primaryCmTool,
};

export default compositeSpecHelpers;
