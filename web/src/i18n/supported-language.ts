export const SUPPORTED_LANGUAGES = [
  'en-US',
  'zh-Hans',
  'zh-Hant',
  'ja-JP',
  'th-TH',
  'vi-VN',
  'es-ES',
  'ru-RU',
  'pt-BR',
  'ko-KR',
] as const;

/**
 * Map a browser or stored language code (e.g. `zh-CN`, `ja`, `en-GB`) to one
 * of the bundled locales. Unknown languages use English.
 */
export function toSupportedLanguage(code: string | undefined | null): string {
  const value = (code || '').trim();
  const exact = SUPPORTED_LANGUAGES.find(
    (lng) => lng.toLowerCase() === value.toLowerCase(),
  );
  if (exact) return exact;
  const lower = value.toLowerCase();
  if (lower.startsWith('zh')) {
    return /^zh[-_](tw|hk|mo|hant)/.test(lower) ? 'zh-Hant' : 'zh-Hans';
  }
  const prefixes: [string, string][] = [
    ['ja', 'ja-JP'],
    ['th', 'th-TH'],
    ['vi', 'vi-VN'],
    ['es', 'es-ES'],
    ['ru', 'ru-RU'],
    ['pt', 'pt-BR'],
    ['ko', 'ko-KR'],
  ];
  for (const [prefix, lng] of prefixes) {
    if (lower === prefix || lower.startsWith(`${prefix}-`)) return lng;
  }
  return 'en-US';
}
