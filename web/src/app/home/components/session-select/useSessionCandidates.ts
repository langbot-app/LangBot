import { useEffect, useMemo, useState } from 'react';
import { backendClient, useCurrentWorkspace } from '@/app/infra/http';
import type { SessionCandidate } from '@/app/infra/entities/session';
import { candidateSearchText, type SessionType } from './session-value';

/** How many recent chats a picker loads before it falls back to server search. */
export const BASE_LIMIT = 200;
const CACHE_TTL_MS = 30_000;

type Page = { candidates: SessionCandidate[]; total: number };

const cache = new Map<string, { at: number; promise: Promise<Page> }>();

function cacheKey(
  scope: string,
  botUuids: readonly string[],
  types: readonly string[],
  q = '',
) {
  return JSON.stringify([scope, [...botUuids].sort(), [...types].sort(), q]);
}

function fetchPage(
  scope: string,
  botUuids: readonly string[],
  types: readonly SessionType[],
  q = '',
): Promise<Page> {
  const key = cacheKey(scope, botUuids, types, q);
  const hit = cache.get(key);
  if (hit && Date.now() - hit.at < CACHE_TTL_MS) return hit.promise;
  const promise = backendClient
    .getSessionCandidates({
      botIds: [...botUuids],
      types: types.length === 2 ? [] : [...types],
      q,
      limit: BASE_LIMIT,
      offset: 0,
    })
    .then(({ candidates, total }) => ({ candidates, total }));
  cache.set(key, { at: Date.now(), promise });
  promise.catch(() => cache.delete(key));
  return promise;
}

/** Drop cached lists, e.g. after a test message created a new chat. */
export function invalidateSessionCandidates() {
  cache.clear();
}

/**
 * Recent chats for the given bots (all bots when empty). Searching filters
 * the loaded list locally; when the workspace has more chats than one page,
 * the query also goes to the server.
 */
export function useSessionCandidates({
  botUuids,
  types,
  query = '',
  enabled = true,
}: {
  botUuids: readonly string[];
  types: readonly SessionType[];
  query?: string;
  enabled?: boolean;
}) {
  const current = useCurrentWorkspace();
  // A recently viewed ID is meaningful only within the current Workspace and account.
  const scope = JSON.stringify([
    current?.workspace.uuid,
    current?.membership.account_uuid,
    current?.placement_generation,
    current?.permissions,
  ]);
  const filterKey = cacheKey(scope, botUuids, types);
  const [loaded, setBase] = useState<{ key: string; page: Page } | null>(null);
  const [matches, setSearched] = useState<{ key: string; page: Page } | null>(
    null,
  );
  const base = loaded?.key === filterKey ? loaded.page : null;
  const [loading, setLoading] = useState(false);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    setLoading(true);
    setError(false);
    fetchPage(scope, botUuids, types)
      .then((page) => !cancelled && setBase({ key: filterKey, page }))
      .catch(() => {
        if (!cancelled) {
          setError(true);
          setBase(null);
        }
      })
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey, enabled]);

  const needle = query.trim().toLowerCase();
  // The loaded list only carries each group's last sender, so a query also
  // goes to the server, which matches every sender and older chats.
  const needsServer = Boolean(enabled && needle && base);
  const searchKey = cacheKey(scope, botUuids, types, needle);
  const searched = matches?.key === searchKey ? matches.page : null;

  useEffect(() => {
    setSearched(null);
    if (!needsServer) return;
    let cancelled = false;
    setSearching(true);
    const timer = window.setTimeout(() => {
      fetchPage(scope, botUuids, types, needle)
        .then((page) => !cancelled && setSearched({ key: searchKey, page }))
        .catch(() => {
          if (!cancelled) {
            setError(true);
            setSearched(null);
          }
        })
        .finally(() => !cancelled && setSearching(false));
    }, 250);
    return () => {
      cancelled = true;
      setSearching(false);
      window.clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [needsServer, searchKey]);

  const candidates = useMemo(() => {
    const all = base?.candidates ?? [];
    if (!needle) return all;
    const local = all.filter((item) =>
      candidateSearchText(item).includes(needle),
    );
    const key = (item: SessionCandidate) => `${item.bot_uuid}:${item.session}`;
    const seen = new Set(local.map(key));
    const extra = (searched?.candidates ?? []).filter(
      (item) => !seen.has(key(item)),
    );
    return [...local, ...extra];
  }, [base, searched, needle]);

  return {
    /** Candidates matching the query. */
    candidates,
    /** Everything loaded without a query, for labelling selected values. */
    known: base?.candidates ?? [],
    loading: loading || searching,
    error,
  };
}
