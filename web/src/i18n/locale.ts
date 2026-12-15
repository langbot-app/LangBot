import i18n from './index';

/**
 * BCP 47 locale for Intl / toLocale*String formatting.
 *
 * Calls without a locale use the browser's language, so an English UI in a
 * Chinese browser rendered dates like "12月14日". Format with the UI language
 * instead (i18n.language is pinned to a bundled locale such as zh-Hans).
 */
export function uiLocale(): string {
  return i18n.resolvedLanguage || i18n.language || 'en-US';
}
