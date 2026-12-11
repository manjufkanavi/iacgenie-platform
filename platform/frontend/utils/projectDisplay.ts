// SPDX-License-Identifier: MPL-2.0
/**
 * Project display helpers — P0.5 (duplicate project names).
 *
 * WHY THIS FILE EXISTS
 * --------------------
 * The dropdown once rendered two projects literally named `prod-aws-platform`
 * with no way to tell them apart. The backend now refuses NEW duplicates per
 * owner, but the legacy rows are deliberately kept (no migration), so the UI
 * must stay self-disambiguating for what already exists. Everything that turns
 * project rows into human-facing text lives here so the rule is written ONCE
 * and covered by `tests/projectDisplay.test.ts` (the `utils/runLabels.ts`
 * precedent).
 *
 * RULES ENFORCED HERE
 * • Lists render most-recently-updated first ({@link sortByUpdatedDesc});
 *   ISO strings compare lexicographically and Array.sort is stable, so ties
 *   keep API order.
 * • A name occurring >= 2 times renders as `<name> · <first4idchars>`;
 *   unique names render raw. The suffix is computed at RENDER time only and
 *   never written back — edits/persistence keep seeing true names.
 */

/** Minimal shape {@link sortByUpdatedDesc} understands. Fields optional on purpose. */
export interface SortableProject {
  created_at?: string | null;
  updated_at?: string | null;
}

/** Minimal shape {@link projectDisplayNames} understands. */
export interface DisplayableProject {
  id: string;
  name: string;
}

/**
 * Newest-first ordering: key = `updated_at || created_at || ''`. Missing
 * timestamps sink to the end; equal keys keep their incoming (API) order
 * because `Array.prototype.sort` is stable.
 */
export function sortByUpdatedDesc<T extends SortableProject>(list: T[]): T[] {
  const sortKey = (item: T): string => item.updated_at || item.created_at || '';
  return [...list].sort((a, b) => {
    const keyA = sortKey(a);
    const keyB = sortKey(b);
    if (keyA === keyB) return 0;
    return keyA < keyB ? 1 : -1;
  });
}

/**
 * Maps project id → display name. Names occurring >= 2 times get a
 * ` · ${id.slice(0, 4)}` suffix (e.g. `prod-aws-platform · a1b2`); every
 * other name is returned unchanged. Ids are uuid4-hex, so collisions among
 * currently-duplicated names are negligible.
 */
export function projectDisplayNames(projects: DisplayableProject[]): Map<string, string> {
  const counts = new Map<string, number>();
  for (const project of projects) {
    counts.set(project.name, (counts.get(project.name) || 0) + 1);
  }
  const displayNames = new Map<string, string>();
  for (const project of projects) {
    const count = counts.get(project.name) || 0;
    displayNames.set(
      project.id,
      count >= 2 ? `${project.name} · ${project.id.slice(0, 4)}` : project.name,
    );
  }
  return displayNames;
}
