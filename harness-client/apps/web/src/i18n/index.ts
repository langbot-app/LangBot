import i18n from 'i18next';
import LanguageDetector from 'i18next-browser-languagedetector';
import { initReactI18next } from 'react-i18next';
import enUS from './locales/en-US';
import zhHans from './locales/zh-Hans';

void i18n.use(LanguageDetector).use(initReactI18next).init({
  resources: { 'en-US': { translation: enUS }, 'zh-Hans': { translation: zhHans } },
  fallbackLng: 'en-US',
  supportedLngs: ['en-US', 'zh-Hans'],
  interpolation: { escapeValue: false },
  detection: {
    order: ['localStorage', 'navigator'],
    lookupLocalStorage: 'langbot_language',
    caches: ['localStorage'],
    convertDetectedLanguage: (language: string) => /^zh(?:-|$)/i.test(language) ? 'zh-Hans' : 'en-US',
  },
});

export default i18n;
