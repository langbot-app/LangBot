import { useMemo } from 'react';
import { Position, useStore, type ReactFlowState } from '@xyflow/react';
import { netOf } from '../lib/nets';
import type { DataLink } from '../lib/ports';
import { routeWires, type Box, type Wire } from '../lib/route';

/** Where the ports of these lines are, as text so that it compares by value. */
const ports = (links: DataLink[]) => (state: ReactFlowState) =>
  JSON.stringify(
    links.map((link) => {
      const source = state.nodeLookup.get(link.source)?.internals;
      const target = state.nodeLookup.get(link.target)?.internals;
      const out = source?.handleBounds?.source?.find(
        (handle) =>
          handle.id === `out:${link.key}` && handle.position === Position.Right,
      );
      const into = target?.handleBounds?.target?.find(
        (handle) => handle.id === `in:${link.field}`,
      );
      if (!source || !target || !out || !into) return null;
      const from = source.positionAbsolute;
      const to = target.positionAbsolute;
      return [
        from.x + out.x + out.width,
        from.y + out.y + out.height / 2,
        to.x + into.x,
        to.y + into.y + into.height / 2,
        to.y,
      ].map(Math.round);
    }),
  );

/** The path of every variable line. */
export function useRoutes(links: DataLink[], cards: Box[]) {
  const places = useStore(useMemo(() => ports(links), [links]));
  return useMemo(() => {
    const wires: Wire[] = [];
    (JSON.parse(places) as (number[] | null)[]).forEach((place, index) => {
      const link = links[index];
      if (!place || !link) return;
      const [x, y, toX, toY, targetTop] = place;
      wires.push({
        id: link.id,
        net: netOf(link),
        source: { x, y },
        target: { x: toX, y: toY },
        targetTop,
      });
    });
    return routeWires(wires, cards);
  }, [places, links, cards]);
}
