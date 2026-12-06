// Pure ranking for the sidebar's global search. No React or i18n here so the
// logic is unit-testable under `node --test`.

export type SearchGroup =
  | 'action'
  | 'page'
  | 'bot'
  | 'agent'
  | 'knowledge'
  | 'extension'
  | 'pluginPage'
  | 'settings';

export interface SearchEntry {
  /** Stable key, unique across all groups (used for "recent" memory). */
  key: string;
  group: SearchGroup;
  /** The text the user mostly searches by (entity name, page name). */
  title: string;
  /** Secondary text: type label, description, ids, synonyms. */
  keywords?: string[];
  /** ISO timestamp; newer entries win ties. */
  updatedAt?: string;
  /** Score multiplier; < 1 keeps e.g. "New …" actions below real objects. */
  weight?: number;
}

export interface RankedEntry<T extends SearchEntry> {
  entry: T;
  score: number;
}

export function normalizeSearchText(value: string): string {
  return value.normalize('NFKC').toLowerCase().replace(/\s+/g, ' ').trim();
}

export function tokenizeQuery(query: string): string[] {
  const normalized = normalizeSearchText(query);
  return normalized ? normalized.split(' ') : [];
}

const WORD_BOUNDARY = /[\s\-_./:()[\]]/;

function isSubsequence(token: string, text: string): boolean {
  let index = 0;
  for (const char of text) {
    if (char === token[index]) index += 1;
    if (index === token.length) return true;
  }
  return token.length === 0;
}

/** Score one query token against the title. 0 means no match. */
export function scoreTitle(token: string, title: string): number {
  if (!token) return 0;
  if (title === token) return 100;
  if (title.startsWith(token)) return 80;
  const at = title.indexOf(token);
  if (at > 0) return WORD_BOUNDARY.test(title[at - 1]) ? 65 : 45;
  // Loose "bt" → "bot" style matching only for 2+ char tokens; a single char
  // subsequence matches nearly everything and would only add noise.
  if (token.length >= 2 && isSubsequence(token, title)) return 15;
  return 0;
}

/** Score one query token against secondary keywords. 0 means no match. */
export function scoreKeywords(token: string, keywords: string[]): number {
  let best = 0;
  for (const keyword of keywords) {
    if (!keyword) continue;
    if (keyword === token) best = Math.max(best, 35);
    else if (keyword.startsWith(token)) best = Math.max(best, 25);
    else if (keyword.includes(token)) best = Math.max(best, 15);
  }
  return best;
}

/**
 * Every token must match the title or a keyword (AND semantics), so
 * "机器人 客服" narrows to bots whose name mentions 客服.
 */
export function scoreEntry(tokens: string[], entry: SearchEntry): number {
  if (tokens.length === 0) return 0;
  const title = normalizeSearchText(entry.title);
  const keywords = (entry.keywords ?? []).map(normalizeSearchText);
  let total = 0;
  for (const token of tokens) {
    const score = Math.max(
      scoreTitle(token, title),
      scoreKeywords(token, keywords),
    );
    if (score === 0) return 0;
    total += score;
  }
  return total * (entry.weight ?? 1);
}

function timestamp(value?: string): number {
  if (!value) return 0;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? 0 : parsed;
}

export function rankEntries<T extends SearchEntry>(
  query: string,
  entries: T[],
  limit = 50,
): RankedEntry<T>[] {
  const tokens = tokenizeQuery(query);
  if (tokens.length === 0) return [];
  const ranked: RankedEntry<T>[] = [];
  for (const entry of entries) {
    const score = scoreEntry(tokens, entry);
    if (score > 0) ranked.push({ entry, score });
  }
  ranked.sort(
    (a, b) =>
      b.score - a.score ||
      timestamp(b.entry.updatedAt) - timestamp(a.entry.updatedAt) ||
      a.entry.title.localeCompare(b.entry.title),
  );
  return ranked.slice(0, limit);
}

/**
 * Group ranked results for display: groups appear in the order of their best
 * hit, each group keeps its internal ranking and is capped at `perGroup`.
 */
export function groupRanked<T extends SearchEntry>(
  ranked: RankedEntry<T>[],
  perGroup = 6,
): Array<{ group: SearchGroup; entries: T[] }> {
  const groups = new Map<SearchGroup, T[]>();
  for (const { entry } of ranked) {
    const list = groups.get(entry.group) ?? [];
    if (list.length < perGroup) list.push(entry);
    groups.set(entry.group, list);
  }
  return [...groups.entries()].map(([group, entries]) => ({ group, entries }));
}

/** Most-recent-first list of keys, de-duplicated and capped. */
export function pushRecentKey(
  recent: string[],
  key: string,
  max = 6,
): string[] {
  return [key, ...recent.filter((item) => item !== key)].slice(0, max);
}
