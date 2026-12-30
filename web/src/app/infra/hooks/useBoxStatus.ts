import { useCallback, useEffect, useRef, useState } from 'react';

import type { ApiRespBoxStatus } from '@/app/infra/entities/api';
import { httpClient } from '@/app/infra/http/HttpClient';

/**
 * Shared hook for Box runtime status — used by every UI surface that needs
 * to gate behaviour on whether the sandbox is available. Returns:
 *
 *   - status: full payload (or null while loading / on error)
 *   - available: convenience flag (status?.available === true)
 *   - disabled: true iff Box is explicitly disabled by config
 *               (status.enabled === false), distinguishing it from
 *               "configured but currently failed"
 *   - hint: a single i18n-key choice for the banner message —
 *           'boxDisabled' / 'boxUnavailable' / null
 *   - refresh: imperative re-fetch
 *
 * Waits ``refreshMs`` (default 30s) after each poll settles before polling again.
 */
export function useBoxStatus(refreshMs = 30_000) {
  const [status, setStatus] = useState<ApiRespBoxStatus | null>(null);
  const [loading, setLoading] = useState(true);

  const sequence = useRef(0);
  const refresh = useCallback(async () => {
    const reqId = ++sequence.current;
    try {
      const data = await httpClient.getBoxStatus();
      if (reqId === sequence.current) setStatus(data);
    } catch {
      if (reqId === sequence.current) setStatus(null);
    } finally {
      if (reqId === sequence.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function poll() {
      await refresh();
      if (active) {
        timer = setTimeout(() => {
          void poll();
        }, refreshMs);
      }
    }
    void poll();
    return () => {
      active = false;
      sequence.current++;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [refresh, refreshMs]);

  const available = status?.available === true;
  const disabled = status?.available === false && status?.enabled === false;
  const hint: 'boxDisabled' | 'boxUnavailable' | null = available
    ? null
    : disabled
      ? 'boxDisabled'
      : !loading
        ? 'boxUnavailable'
        : null;
  // Specific reason from the backend (e.g.
  // ``Configured sandbox backend "nsjail" is unavailable`` or
  // ``docker daemon not running``). Surface this in the failed-state
  // banner so the user sees WHY instead of a generic "unavailable".
  // For the disabled-by-config case the boxDisabled i18n string already
  // carries the reason, so we suppress the duplicate.
  const reason =
    hint === 'boxUnavailable' ? status?.connector_error?.trim() || null : null;

  return { status, loading, available, disabled, hint, reason, refresh };
}
