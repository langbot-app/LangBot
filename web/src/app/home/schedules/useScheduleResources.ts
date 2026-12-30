import { useEffect, useState } from 'react';
import { backendClient } from '@/app/infra/http';
import type { Agent, Bot } from '@/app/infra/entities/api';

/** An empty list needs a creation link. A failed request needs a retry. */
export function useScheduleResources(open: boolean) {
  const [agents, setAgents] = useState<Agent[] | null>();
  const [bots, setBots] = useState<Bot[] | null>();
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    backendClient
      .getAgents()
      .then((data) => {
        if (!cancelled) setAgents(data?.agents ?? null);
      })
      .catch(() => {
        if (!cancelled) setAgents(null);
      });
    backendClient
      .getBots()
      .then((data) => {
        if (!cancelled) setBots(data?.bots ?? null);
      })
      .catch(() => {
        if (!cancelled) setBots(null);
      });
    return () => {
      cancelled = true;
    };
  }, [open, revision]);

  function refresh() {
    setAgents(undefined);
    setBots(undefined);
    setRevision((value) => value + 1);
  }
  return { agents, bots, refresh };
}
