import type { EventBinding } from '@/app/infra/entities/api';
import { eventPatternCovers } from '@/app/home/components/event-patterns/event-pattern-groups';

/** A draft takes its position from the editor. Saved rules use the persisted tie-breaker. */
function orderedBindings(bindings: EventBinding[], saved = false) {
  return bindings
    .map((binding, index) => ({ binding, index }))
    .sort(
      (a, b) =>
        Number(a.binding.enabled === false) -
          Number(b.binding.enabled === false) ||
        (b.binding.priority || 0) - (a.binding.priority || 0) ||
        (saved
          ? (a.binding.order ?? a.index) - (b.binding.order ?? b.index)
          : a.index - b.index),
    );
}

// Keep legacy subscriptions in the form, even though they do not take part in routing.
export function savedBindings(bindings: EventBinding[]) {
  return orderedBindings(bindings, true).map(({ binding }) => binding);
}

export function orderedRoutes(bindings: EventBinding[], saved = false) {
  return orderedBindings(bindings, saved).filter(
    ({ binding }) => binding.target_type !== 'event_processor',
  );
}

/** Only report certain conflicts. Partially overlapping conditions can both be useful. */
export function findRouteConflicts(bindings: EventBinding[], saved = false) {
  const enabled = orderedRoutes(bindings, saved).filter(
    ({ binding }) => binding.enabled !== false,
  );
  const conflicts: { winnerIndex: number; shadowedIndex: number }[] = [];
  const earlier = new Map<string, number[]>();
  for (const [position, { binding, index }] of enabled.entries()) {
    const filters = binding.filters?.length
      ? JSON.stringify(binding.filters)
      : '';
    const covers = (i: number) =>
      eventPatternCovers(
        enabled[i].binding.event_pattern,
        binding.event_pattern,
      );
    const winner = Math.min(
      earlier.get('')?.find(covers) ?? Infinity,
      earlier.get(filters)?.find(covers) ?? Infinity,
    );
    if (winner < position) {
      conflicts.push({
        winnerIndex: enabled[winner].index,
        shadowedIndex: index,
      });
      continue;
    }
    const group = earlier.get(filters) ?? [];
    group.push(position);
    earlier.set(filters, group);
  }
  return conflicts;
}

export function findCatchAllRouteIndex(bindings: EventBinding[]) {
  return (
    orderedRoutes(bindings).find(
      ({ binding }) =>
        binding.enabled !== false &&
        binding.event_pattern === '*' &&
        !binding.filters?.length,
    )?.index ?? -1
  );
}
