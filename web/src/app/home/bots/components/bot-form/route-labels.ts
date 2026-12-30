import type { TFunction } from 'i18next';
import { policyItemLabel } from '@/app/home/monitoring/components/executions/ExecutionTable';

export function eventDescription(event: string, t: TFunction) {
  if (event === '*') return t('bots.eventDescriptions.all');
  if (event.endsWith('.*')) {
    const group = event.slice(0, -2);
    const key = `bots.eventDescriptions.namespace_${group}`;
    const description = t(key);
    return description === key
      ? t('bots.eventDescriptions.namespace', { group })
      : description;
  }
  const key = `bots.eventDescriptions.${event.replace(/\./g, '_')}`;
  const description = t(key);
  return description === key ? t('bots.eventDescriptions.custom') : description;
}

/** Policy rule name from a drop reason such as `bot:<uuid>: trigger.group-respond-rules`. */
function policyReasonLabel(reason: string | null | undefined, t: TFunction) {
  const item = (reason ?? '').split(': ').pop()?.split('.').slice(1).join('.');
  return policyItemLabel(item || reason, t);
}

export function localizedFailureReason(
  failureCode: string | null | undefined,
  fallback: string | null | undefined,
  t: TFunction,
) {
  if (!failureCode) return fallback || '';
  if (failureCode === 'message_policy') {
    return t('bots.routeFailure.message_policy', {
      rule: policyReasonLabel(fallback, t),
    });
  }
  const key = `bots.routeFailure.${failureCode}`;
  const label = t(key);
  if (label === key) return fallback || failureCode;
  // The backend lists the fields the event does have.
  if (failureCode === 'unknown_filter_field' && fallback) {
    return `${label} ${fallback}`;
  }
  return label;
}
