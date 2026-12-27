import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import LanguageDetector from 'i18next-browser-languagedetector';

import enUS from './locales/en-US';
import botSetup from './locales/bot-setup';
import zhHans from './locales/zh-Hans';
import zhHant from './locales/zh-Hant';
import jaJP from './locales/ja-JP';
import thTH from './locales/th-TH';
import viVN from './locales/vi-VN';
import esES from './locales/es-ES';
import ruRU from './locales/ru-RU';
import ptBR from './locales/pt-BR';
import koKR from './locales/ko-KR';
import { toSupportedLanguage } from './supported-language';

i18n
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources: {
      'en-US': {
        translation: { ...enUS, botSetup: botSetup['en-US'] },
      },
      'zh-Hans': {
        translation: { ...zhHans, botSetup: botSetup['zh-Hans'] },
      },
      'zh-Hant': {
        translation: { ...zhHant, botSetup: botSetup['zh-Hant'] },
      },
      'ja-JP': {
        translation: { ...jaJP, botSetup: botSetup['ja-JP'] },
      },
      'th-TH': {
        translation: { ...thTH, botSetup: botSetup['th-TH'] },
      },
      'vi-VN': {
        translation: { ...viVN, botSetup: botSetup['vi-VN'] },
      },
      'es-ES': {
        translation: { ...esES, botSetup: botSetup['es-ES'] },
      },
      'ru-RU': {
        translation: { ...ruRU, botSetup: botSetup['ru-RU'] },
      },
      'pt-BR': {
        translation: { ...ptBR, botSetup: botSetup['pt-BR'] },
      },
      'ko-KR': {
        translation: { ...koKR, botSetup: botSetup['ko-KR'] },
      },
    },
    fallbackLng: 'zh-Hans',
    debug: process.env.NODE_ENV === 'development',
    interpolation: {
      escapeValue: false, // React already escapes values
    },
    detection: {
      order: ['localStorage', 'navigator'],
      lookupLocalStorage: 'langbot_language',
      caches: ['localStorage'],
    },
  });

export { SUPPORTED_LANGUAGES, toSupportedLanguage } from './supported-language';

// The detector reports the raw browser code (e.g. `zh-CN`) when nothing is
// saved, while i18next renders a fallback bundle. Code that reads
// i18n.language (plan copy, notices, plugin labels, currency) would then
// disagree with the visible UI, so pin it to a bundled locale.
function pinSupportedLanguage() {
  const supported = toSupportedLanguage(i18n.language);
  if (i18n.language !== supported) void i18n.changeLanguage(supported);
}
if (i18n.isInitialized) pinSupportedLanguage();
else i18n.on('initialized', pinSupportedLanguage);
i18n.on('languageChanged', pinSupportedLanguage);

export default i18n;
