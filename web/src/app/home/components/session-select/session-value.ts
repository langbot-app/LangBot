/**
 * Session selector values: ``person_<id>`` / ``group_<id>`` strings, the same
 * launcher format used by message policy access lists and monitoring. Kept
 * free of runtime imports so it can be unit tested directly.
 */

import type {
  SessionCandidate,
  SessionType,
} from '@/app/infra/entities/session';

export type { SessionCandidate, SessionType };

export const SESSION_TYPES: readonly SessionType[] = ['person', 'group'];

export interface SessionRules {
  /** Allowed session types; empty or missing means both. */
  types?: readonly SessionType[];
  /** Accept wildcard entries such as ``group_*`` or ``*_123``. */
  allowWildcard?: boolean;
}

export type SessionValidation =
  | { ok: true; value: string; type: SessionType | '*'; id: string }
  | { ok: false; reason: 'empty' | 'format' | 'wildcard' | 'type' };

export function allowedTypes(types?: readonly string[] | null): SessionType[] {
  const picked = (types ?? []).filter((type): type is SessionType =>
    SESSION_TYPES.includes(type as SessionType),
  );
  return picked.length ? picked : [...SESSION_TYPES];
}

/** Split a stored value without validating it; ``null`` when it has no prefix. */
export function splitSession(
  value: string,
): { type: string; id: string } | null {
  const index = value.indexOf('_');
  if (index <= 0 || index === value.length - 1) return null;
  return { type: value.slice(0, index), id: value.slice(index + 1) };
}

export function isWildcardSession(value: string): boolean {
  return value.includes('*');
}

/**
 * Validate a hand-typed value. When only one session type is allowed, a bare
 * ID (``12345``) is accepted and prefixed with that type.
 */
export function validateSession(
  input: string,
  rules: SessionRules = {},
): SessionValidation {
  const raw = input.trim();
  if (!raw) return { ok: false, reason: 'empty' };
  const types = allowedTypes(rules.types);
  let parts = splitSession(raw);
  const known =
    parts &&
    (parts.type === '*' || SESSION_TYPES.includes(parts.type as SessionType));
  if (!known) {
    if (types.length !== 1 || raw.includes(' ')) {
      return { ok: false, reason: 'format' };
    }
    parts = { type: types[0], id: raw };
  }
  const { type, id } = parts as { type: string; id: string };
  if (!id || /\s/.test(id)) return { ok: false, reason: 'format' };
  const wildcard = type === '*' || id.includes('*');
  if (wildcard && !rules.allowWildcard)
    return { ok: false, reason: 'wildcard' };
  if (type !== '*' && !types.includes(type as SessionType)) {
    return { ok: false, reason: 'type' };
  }
  if (type === '*' && id.includes('*')) return { ok: false, reason: 'format' };
  return {
    ok: true,
    value: `${type}_${id}`,
    type: type as SessionType | '*',
    id,
  };
}

/** What a selected value or candidate is called in the UI. */
export function sessionTitle(
  candidate: Pick<SessionCandidate, 'type' | 'id' | 'display_name'>,
): string {
  return candidate.display_name || candidate.id;
}

/** Lowercased text a candidate is matched against when searching locally. */
export function candidateSearchText(candidate: SessionCandidate): string {
  return [
    candidate.session,
    candidate.display_name,
    candidate.last_sender_name,
    candidate.bot_name,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
}

/** Group candidates by bot, keeping the server's most-recent-first order. */
export function groupCandidatesByBot(
  candidates: readonly SessionCandidate[],
): { botUuid: string; botName: string; items: SessionCandidate[] }[] {
  const groups = new Map<
    string,
    { botUuid: string; botName: string; items: SessionCandidate[] }
  >();
  for (const candidate of candidates) {
    let group = groups.get(candidate.bot_uuid);
    if (!group) {
      group = {
        botUuid: candidate.bot_uuid,
        botName: candidate.bot_name || candidate.bot_uuid,
        items: [],
      };
      groups.set(candidate.bot_uuid, group);
    }
    group.items.push(candidate);
  }
  return [...groups.values()];
}
