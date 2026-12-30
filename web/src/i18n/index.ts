import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import LanguageDetector from 'i18next-browser-languagedetector';

import { indexUx } from './index-ux';
import { knowledgeTasks } from './knowledge-tasks';
import { processorWorkbench } from './processor-workbench';
import { assistantTasks } from './assistant-tasks';
import { botUx } from './bot-ux';
import { botBindings } from './bot-bindings';
import { botWorkspace } from './bot-workspace';
import { extensionUx } from './extension-ux';
import { processorUx } from './processor-ux';
import { resourceUx } from './resource-ux';
import { wizardUx } from './wizard-ux';
import { workspaceUx } from './workspace-ux';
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
import { SUPPORTED_LANGUAGES, toSupportedLanguage } from './supported-language';

const locales = {
  'en-US': enUS,
  'zh-Hans': zhHans,
  'zh-Hant': zhHant,
  'ja-JP': jaJP,
  'th-TH': thTH,
  'vi-VN': viVN,
  'es-ES': esES,
  'ru-RU': ruRU,
  'pt-BR': ptBR,
  'ko-KR': koKR,
};

const resources = Object.fromEntries(
  SUPPORTED_LANGUAGES.map((locale) => [
    locale,
    {
      translation: {
        ...locales[locale],
        botSetup: botSetup[locale],
        botUx: botUx[locale],
        indexUx: indexUx[locale],
        knowledgeTasks: knowledgeTasks[locale],
        processorWorkbench: processorWorkbench[locale],
        assistantTasks: assistantTasks[locale],
        botBindings: botBindings[locale],
        botWorkspace: botWorkspace[locale],
        extensionUx: extensionUx[locale],
        processorUx: processorUx[locale],
        resourceUx: resourceUx[locale],
        wizardUx: wizardUx[locale],
        workspaceUx: workspaceUx[locale],
      },
    },
  ]),
);

i18n
  .use(LanguageDetector)
  .use(initReactI18next)
  .init({
    resources,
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
  if (typeof document !== 'undefined')
    document.documentElement.lang = supported;
  if (i18n.language !== supported) void i18n.changeLanguage(supported);
}
if (i18n.isInitialized) pinSupportedLanguage();
else i18n.on('initialized', pinSupportedLanguage);
i18n.on('languageChanged', pinSupportedLanguage);

export default i18n;
