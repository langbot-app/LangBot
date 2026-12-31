const UNITS = ['B', 'KB', 'MB', 'GB', 'TB'];

export interface FormatBytesOptions {
  /** Index in B, KB, MB, GB, TB of the smallest unit to use. */
  minUnit?: number;
  /** Index in B, KB, MB, GB, TB of the largest unit to use. */
  maxUnit?: number;
  /** Decimal places for a value above bytes. */
  digits?: (value: number) => number;
}

/**
 * Formats a byte count. The unit is picked after rounding, so a value just under the next unit
 * moves up instead of reading 1024: 1048575 bytes is "1.0 MB", not "1024.0 KB".
 */
export function formatBytes(
  bytes: number,
  {
    minUnit = 0,
    maxUnit = UNITS.length - 1,
    digits = () => 1,
  }: FormatBytesOptions = {},
): string {
  const text = (value: number, unit: number) =>
    unit === 0 ? `${value}` : value.toFixed(digits(value));
  let unit = minUnit;
  let value = bytes / 1024 ** minUnit;
  while (unit < maxUnit && Number(text(value, unit)) >= 1024) {
    value /= 1024;
    unit += 1;
  }
  return `${text(value, unit)} ${UNITS[unit]}`;
}
