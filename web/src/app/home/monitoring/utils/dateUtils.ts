import { DateRange, TimeRangeOption } from '../types/monitoring';

import { uiLocale } from '@/i18n/locale';
/**
 * Get date range based on preset time range option
 */
export function getPresetDateRange(option: TimeRangeOption): DateRange | null {
  if (option === 'custom') return null;

  const now = new Date();
  const from = new Date();

  switch (option) {
    case 'lastHour':
      from.setHours(now.getHours() - 1);
      break;
    case 'last6Hours':
      from.setHours(now.getHours() - 6);
      break;
    case 'last24Hours':
      from.setHours(now.getHours() - 24);
      break;
    case 'last7Days':
      from.setDate(now.getDate() - 7);
      break;
    case 'last90Days':
    case 'last180Days':
    case 'last365Days':
    case 'last30Days':
      from.setTime(
        now.getTime() - Number(option.match(/\d+/)?.[0] ?? 30) * 86400000,
      );
      break;
    default:
      return null;
  }

  return { from, to: now };
}

/**
 * Format timestamp to readable string
 */
export function formatTimestamp(date: Date): string {
  const now = new Date();
  const diff = now.getTime() - date.getTime();
  const seconds = Math.floor(diff / 1000);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const days = Math.floor(hours / 24);

  if (seconds < 60) return `${seconds}s ago`;
  if (minutes < 60) return `${minutes}m ago`;
  if (hours < 24) return `${hours}h ago`;
  if (days < 7) return `${days}d ago`;

  return date.toLocaleString(uiLocale());
}

/**
 * Format date to YYYY-MM-DD
 */
export function formatDate(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

/**
 * Format date to YYYY-MM-DD HH:MM:SS
 */
export function formatDateTime(date: Date): string {
  const dateStr = formatDate(date);
  const hours = String(date.getHours()).padStart(2, '0');
  const minutes = String(date.getMinutes()).padStart(2, '0');
  const seconds = String(date.getSeconds()).padStart(2, '0');
  return `${dateStr} ${hours}:${minutes}:${seconds}`;
}

/**
 * Format duration in seconds to readable string
 */
export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

/**
 * Check if date is within range
 */
export function isDateInRange(date: Date, range: DateRange | null): boolean {
  if (!range) return true;
  return date >= range.from && date <= range.to;
}

/**
 * Parse date string to Date object
 */
export function parseDate(dateStr: string): Date {
  return new Date(dateStr);
}

/**
 * Parse a UTC timestamp string from the backend into a Date object.
 *
 * The backend stores all monitoring timestamps in UTC but serializes them
 * as naive ISO strings (e.g. "2026-03-25T14:30:00") without a timezone
 * designator. JavaScript's `new Date()` would treat such strings as local
 * time, causing the displayed time to be off by the user's UTC offset.
 *
 * This function appends 'Z' when the string has no timezone info, so that
 * `new Date()` correctly interprets it as UTC.
 */
export function parseUTCTimestamp(timestamp: string): Date {
  // If the string already contains timezone info ('Z', '+', or '-' offset), parse as-is
  if (/Z|[+-]\d{2}:\d{2}$/.test(timestamp)) {
    return new Date(timestamp);
  }
  return new Date(timestamp + 'Z');
}

/**
 * Resolve a monitoring time window to ISO start/end strings.
 *
 * Single source of the window semantics for the dashboard, the unified
 * execution list, and the feedback queries.
 */
export function resolveMonitoringWindow(
  timeRange: TimeRangeOption,
  customDateRange: DateRange | null,
): { startTime: string; endTime: string } {
  const now = new Date();
  let startTime: Date | null = null;

  switch (timeRange) {
    case 'lastHour':
      startTime = new Date(now.getTime() - 60 * 60 * 1000);
      break;
    case 'last6Hours':
      startTime = new Date(now.getTime() - 6 * 60 * 60 * 1000);
      break;
    case 'last24Hours':
      startTime = new Date(now.getTime() - 24 * 60 * 60 * 1000);
      break;
    case 'last7Days':
      startTime = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
      break;
    case 'last90Days':
    case 'last180Days':
    case 'last365Days':
    case 'last30Days':
      startTime = new Date(
        now.getTime() - Number(timeRange.match(/\d+/)?.[0] ?? 30) * 86400000,
      );
      break;
    case 'custom':
      if (customDateRange) {
        startTime = customDateRange.from;
      }
      break;
  }

  const endTime =
    timeRange === 'custom' && customDateRange ? customDateRange.to : now;

  return {
    startTime: (startTime ?? now).toISOString(),
    endTime: endTime.toISOString(),
  };
}
