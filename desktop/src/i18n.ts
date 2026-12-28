import { useSyncExternalStore } from 'react';
import en from './locales/en';
import es from './locales/es';
import ja from './locales/ja';
import ko from './locales/ko';
import pt from './locales/pt';
import ru from './locales/ru';
import th from './locales/th';
import vi from './locales/vi';
import zhHans, { type Dict } from './locales/zh-Hans';
import zhHant from './locales/zh-Hant';

/** UI languages, the same set the LangBot web UI ships. */
export const LANGUAGES = [
  { code: 'zh-Hans', label: '简体中文' },
  { code: 'zh-Hant', label: '繁體中文' },
  { code: 'en', label: 'English' },
  { code: 'ja', label: '日本語' },
  { code: 'es', label: 'Español' },
  { code: 'ru', label: 'Русский' },
  { code: 'th', label: 'ไทย' },
  { code: 'vi', label: 'Tiếng Việt' },
  { code: 'pt', label: 'Português (Brasil)' },
  { code: 'ko', label: '한국어' },
] as const;
export type Language = (typeof LANGUAGES)[number]['code'];

const DICTS: Record<Language, Dict> = { 'zh-Hans': zhHans, 'zh-Hant': zhHant, en, ja, es, ru, th, vi, pt, ko };
const LANGUAGE_KEY = 'langbot-desktop.language';
const THEME_KEY = 'langbot-desktop.theme';

/** Best match for a BCP 47 tag such as navigator.language. */
export function matchLanguage(tag: string): Language {
  const value = tag.toLowerCase();
  if (value.startsWith('zh')) {
    return /hant|-tw|-hk|-mo/.test(value) ? 'zh-Hant' : 'zh-Hans';
  }
  const base = value.split(/[-_]/)[0];
  return (LANGUAGES.find((l) => l.code === base)?.code as Language | undefined) ?? 'en';
}

function storedLanguage(): Language | null {
  const value = localStorage.getItem(LANGUAGE_KEY);
  return value && value in DICTS ? (value as Language) : null;
}

let language: Language = storedLanguage() ?? matchLanguage(navigator.language);
let current: Dict = DICTS[language];
const listeners = new Set<() => void>();

function emit() {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * A view of the current dictionary that follows language switches. Nested
 * plain objects are wrapped too, so `const s = t.settings` taken at module load
 * still reads the active language; arrays and functions are returned as is.
 */
function live<T extends object>(get: () => T): T {
  return new Proxy({} as T, {
    get(_, key) {
      const value = (get() as Record<PropertyKey, unknown>)[key];
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        return live(() => (get() as Record<PropertyKey, object>)[key]);
      }
      return value;
    },
    has: (_, key) => key in get(),
    ownKeys: () => Reflect.ownKeys(get()),
    getOwnPropertyDescriptor: (_, key) => Reflect.getOwnPropertyDescriptor(get(), key),
  });
}

export const t: Dict = live(() => current);

export function getLanguage(): Language {
  return language;
}

export function setLanguage(next: Language) {
  if (!(next in DICTS) || next === language) return;
  language = next;
  current = DICTS[next];
  localStorage.setItem(LANGUAGE_KEY, next);
  document.documentElement.lang = next;
  emit();
}

/** Re-renders the caller when the language changes. */
export function useLanguage(): Language {
  return useSyncExternalStore(subscribe, getLanguage);
}

/** lbctl only localizes to Chinese or English. */
export function lbctlLanguage(lang: Language = language): 'zh' | 'en' {
  return lang.startsWith('zh') ? 'zh' : 'en';
}

export type Theme = 'system' | 'light' | 'dark';
let theme: Theme = ((): Theme => {
  const value = localStorage.getItem(THEME_KEY);
  return value === 'light' || value === 'dark' ? value : 'system';
})();

function applyTheme() {
  const root = document.documentElement;
  if (theme === 'system') delete root.dataset.theme;
  else root.dataset.theme = theme;
}
applyTheme();
document.documentElement.lang = language;

export function getTheme(): Theme {
  return theme;
}

export function setTheme(next: Theme) {
  theme = next;
  if (next === 'system') localStorage.removeItem(THEME_KEY);
  else localStorage.setItem(THEME_KEY, next);
  applyTheme();
  emit();
}

export function useTheme(): Theme {
  return useSyncExternalStore(subscribe, getTheme);
}
