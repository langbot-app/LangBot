<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p dir="rtl"><strong>وكلاء الذكاء الاصطناعي (AI agents) التي تعمل داخل محادثاتك.</strong></p>

<p dir="rtl">أدخل مساعدي ذكاء اصطناعي إلى Slack وDiscord وTelegram وWeChat وQQ وLark وغيرها من تطبيقات المحادثة لرعاية مجتمعك، وتخفيف المهام الروتينية عن فريقك، والإجابة عن أسئلة العملاء. مفتوح المصدر: استضفه بنفسك أو استخدمه عبر الإنترنت.</p>

<a href="https://langbot.app">الموقع الإلكتروني</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">التوثيق</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ar_cloud">استخدمه عبر الإنترنت</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ar_market">سوق الامتدادات</a> ｜
<a href="https://langbot.app/en/roadmap">خارطة الطريق</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / العربية / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

<div dir="rtl">

---

<p align="center">
<img src="res/langbot-overview.png" alt="لوحة تحكم LangBot على الويب تعرض محرر سير العمل، ومحادثة تصحيح مباشرة، والمراقبة، وإعدادات النماذج" width="720"/>
</p>

## ما الذي يستطيع LangBot فعله

- **رعاية مجتمعك**: يجيب الروبوت عن الأسئلة، ويشارك في النقاشات، ويساعد في حفظ النظام داخل مجموعات Discord أو Telegram أو QQ. وحين يسأل الأعضاء الجدد من أين يبدؤون، يرد الروبوت اعتمادًا على توثيق مجتمعك. راجع [نشر روبوت ذكاء اصطناعي متعدد المنصات في 5 دقائق](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) و[ربط DeepSeek بـ WeChat وDiscord وTelegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **مساعدة فريقك**: اربط LangBot بـ Slack أو Lark أو DingTalk أو WeCom ليتمكن زملاؤك من البحث في المستندات الداخلية، وتلخيص النقاشات، أو إنجاز الطلبات الروتينية داخل المحادثة. هل بنيت وكيلًا في Dify بالفعل؟ اربطه مباشرة بقنواتك باتباع [تشغيل وكيل Dify في Discord وTelegram وSlack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **أتمتة المهام الروتينية**: شغّل التذكيرات المجدولة، والتسجيل في الفعاليات، وتحويل التنبيهات في صورة سير عمل (workflow) يُطلَق بالوقت أو بأحداث المنصة. يمكنك ربط مسارات n8n القائمة أو بناء الخطوات على مساحة التصميم المرئية (canvas) في LangBot؛ راجع [بناء روبوت محادثة مدعوم بـ n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **الإجابة عن أسئلة العملاء**: ضع أدلة منتجك والأسئلة الشائعة والأسعار في قاعدة معرفة (knowledge base) ليجيب الروبوت عن الأسئلة المتكررة في خدمة عملاء WeCom أو في حساب WeChat الرسمي.

---

## البدء السريع

يتطلب البدء ثلاث خطوات: اختر تطبيق محادثة، واختر نموذج ذكاء اصطناعي، وأرسل رسالة تجريبية.

### خدمة LangBot Cloud (موصى بها)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ar_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ar_cloud)

لا حاجة إلى كتابة أي شيفرة ولا إلى استئجار خادم. تتضمن الباقة المجانية نماذج LangBot (LangBot Models) فلا تحتاج إلى مفتاح API خاص بك، وتتصل منصات مثل QQ بمسح رمز QR.

### تطبيق سطح المكتب (macOS / Windows)

على macOS أو Windows، نوصي باستخدام [تطبيق سطح المكتب](https://langbot.app/en/desktop). نزّل المثبّت وافتحه، وسيبدأ LangBot بالعمل. لا تحتاج إلى تثبيت Python أو Docker، ويمكنك تشغيل LangBot وإيقافه وترقيته من مشغّل التطبيق. وهو حاليًا في مرحلة تجريبية (beta).

لا يعمل تطبيق سطح المكتب إلا أثناء تشغيل حاسوبك. وللحصول على روبوت يبقى متصلًا على مدار الساعة، استخدم LangBot Cloud المذكور أعلاه أو انشره على خادم بأحد الخيارات أدناه.

<p align="center">
<img src="res/langbot-desktop.png" alt="مشغّل LangBot Desktop بجوار نافذة البدء السريع في LangBot" width="720"/>
</p>

### الاستضافة الذاتية بسطر واحد (Self-Hosting)

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

يثبّت هذا الأمر [lbctl](https://github.com/langbot-app/langbot-cli)، وهو واجهة سطر الأوامر (CLI) الخاصة بـ LangBot، ثم يشغّل LangBot بشكل أصلي (مع إعداد Python تلقائيًا) أو عبر Docker. لا يتطلب صلاحيات المسؤول. وعند انتهائه افتح `http://localhost:5300`. شغّل `lbctl upgrade` متى أردت الترقية.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

استخدم `--profile all` بدلًا من ذلك لتضمين مُصيِّر HTML (HTML renderer).

### المزيد من خيارات النشر

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

راجع التوثيق الخاص بـ [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [التثبيت اليدوي](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## ابقَ على اطلاع

اضغط على Star وWatch في أعلى صفحة [المستودع](https://github.com/langbot-app/LangBot) لمتابعة الإصدارات والتحديثات الجديدة.

![star gif](https://langbot.app/star.gif)

---

## تطبيقات المحادثة المدعومة

### المنصات المدعومة رسميًا

| المنصة | ملاحظات |
|---|---|
| Discord | دعم رسمي |
| Telegram | دعم رسمي |
| Slack | دعم رسمي |
| LINE | دعم رسمي |
| QQ | حساب شخصي وروبوت رسمي (القنوات والرسائل الخاصة ومحادثات المجموعات) |
| WeChat | WeChat الشخصي والحساب الرسمي |
| WeCom | رسائل التطبيقات، وخدمة العملاء، وروبوت الذكاء الاصطناعي |
| Lark | دعم رسمي |
| DingTalk | دعم رسمي |

### المنصات التي يصونها المجتمع

هذه المحوّلات (adapters) يصونها المجتمع ولا تشملها تغطية الاختبار الرسمية:

- **KOOK**
- **Matrix** (يمكنه الربط مع Signal وWhatsApp وغيرهما)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)

لمعرفة تفاصيل كل منصة، مثل دعم الردود المتدفقة (streaming) والوسائط، راجع [ميزات المنصات](https://langbot.app/docs/en/insight/platform-features).

---

## النماذج والأدوات المدعومة للذكاء الاصطناعي

يمكنك ربط أبرز النماذج السحابية، ومنها OpenAI وAnthropic Claude وGoogle Gemini وDeepSeek وQwen / Alibaba Cloud Bailian وZhipu وMoonshot وxAI، أو تشغيل نماذج محلية عبر Ollama وLM Studio. كما يمكنك توصيل تطبيقات قائمة من Dify وCoze وn8n وLangflow، وربط أدوات خارجية عبر MCP.

اطّلع على القائمة الكاملة للمزوّدين المدعومين في [التوثيق](https://langbot.app/docs/en/insight/features).

---

## القدرات

- **داخل تطبيقات المحادثة التي يستخدمها الناس بالفعل**: لا يضطر أحد إلى تغيير أدواته أو تثبيت تطبيق جديد، ويمكنك إدارة جميع تطبيقات المحادثة من لوحة تحكم (dashboard) واحدة.
- **يعمل مع الذكاء الاصطناعي الذي تملكه بالفعل**: اختر نموذجًا مباشرة، أو اربط تطبيق Dify أو Coze أو n8n قائمًا، أو حمّل مستنداتك الخاصة في قاعدة المعرفة.
- **سير العمل للمهام المتكررة**: أخبر مساعد مساحة العمل (Workspace) بما تريد أتمتته، فيبني سير العمل على مساحة التصميم، ويجري اختبارًا، ويفعّله بعد تأكيدك.

تدعم المحادثات السياق عبر جولات متعددة، واستدعاء الأدوات، والصور والملفات، والردود المتدفقة، وبيئة معزولة (sandbox) لتنفيذ الشيفرة. وتدير الروبوتات والمعالجات (Chat / Agent / Workflow) وقواعد المعرفة من لوحة التحكم على الويب دون تعديل ملفات التهيئة يدويًا، ويمكنك دعوة زملائك للتعاون. ولإضافة قدرات أخرى، ثبّت الإضافات (plugins) وخوادم MCP والمهارات (Skills) من [سوق الامتدادات](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ar_market)، أو اكتب إضافتك الخاصة. تجد مزيدًا من التفاصيل في [الميزات](https://langbot.app/docs/en/insight/features).

### مصمم للأعمال وعمليات الفرق

- **بيئة تشغيل موثوقة**: معالجة الاستثناءات، وتحديد معدل الطلبات، والتحكم في الوصول، وتصفية الكلمات الحساسة.
- **قابلية الرصد (Observability)**: سجل الرسائل، وسجلات استدعاءات النماذج، ومراقبة الاستخدام ونسبة النجاح، والتنبيهات.
- **التعاون القائم على الأدوار**: مساحات عمل متعددة المستخدمين بأدوار ثابتة (التهيئة، والعمليات اليومية، والقراءة فقط) ودعوات للأعضاء، فلا يحتاج أحد إلى مشاركة كلمة مرور المسؤول.
- **تصدير البيانات**: يمكن للأعضاء المخوّلين تصدير سجلات الرسائل وسجلات استدعاءات النماذج وملاحظات المستخدمين إلى ملفات CSV.
- **الترخيص والدعم**: مرخّص بموجب [رخصة مجتمع LangBot](LICENSE) المبنية على Apache 2.0، ويُسمح بالاستخدام التجاري؛ أما تقديم الخدمات لأكثر من 5 عملاء تجاريين فيتطلب إذنًا كتابيًا. ويتوفر دعم للمؤسسات حين يحتاج فريقك إلى دعم مباشر.

---

## دع وكلاء الذكاء الاصطناعي ينشرون LangBot ويديرونه

إذا كنت تستخدم وكلاء برمجة مثل Claude Code وCodex وCursor، فانسخ هذا الموجّه (prompt) ليتمكن الوكيل من تثبيت LangBot وتهيئته والتحقق منه نيابةً عنك:

```text
Read https://langbot.app/llms.txt first and follow its official guidance to help me deploy and use LangBot, install the LangBot CLI, and configure and manage my instance with the CLI. Adapt to my goals and environment, reuse an existing instance when possible, and verify a real message and reply on my target chat app. Reply in Arabic.
```

يوفّر المستودع والأدوات كذلك واجهات منظّمة للوكلاء:

- **خادم MCP المدمج**: يتيح نقطة نهاية `/mcp` تتطلب المصادقة بمفتاح API (يُهيَّأ ضمن **API & MCP** في لوحة التحكم على الويب) لإدارة الروبوتات والمعالجات والإضافات والنماذج.
- **واجهة سطر الأوامر (`lbctl`)**: تتيح [LangBot CLI](https://github.com/langbot-app/langbot-cli) المستقلة للوكلاء إدارة مثيل (instance) قيد التشغيل من الطرفية عبر Service API.
- **`skills/` داخل المستودع**: يغطي الدليل [`skills/`](skills/) تطوير الإضافات، وتطوير النواة، والاختبار الشامل (end-to-end)، والنشر، واستخدام MCP.
- **`AGENTS.md`**: يأتي ضمن المستودع ([`AGENTS.md`](AGENTS.md)) ويتضمن ملاحظات عن البنية وأعراف التطوير.
- **`llms.txt`**: تعليمات مقروءة آليًا لوكلاء الذكاء الاصطناعي على `https://langbot.app/llms.txt`.
- **خادم LangBot Space MCP**: يوفّر [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ar_space) خادم MCP يتطلب المصادقة برمز وصول شخصي (Personal Access Token)، ليتمكن الوكلاء من البحث في الإضافات وخوادم MCP والمهارات (Skills) في سوق الامتدادات وفحصها.

---

## المجتمع

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [مجتمع Discord](https://discord.gg/wdNEHETs87)

---

## المساهمون

شكرًا لجميع [المساهمين](https://github.com/langbot-app/LangBot/graphs/contributors) الذين ساعدوا في تحسين LangBot:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[مصدر التوثيق](https://github.com/langbot-app/LangBot/tree/master/docs) · [أرشيف langbot-docs](https://github.com/langbot-app/langbot-docs)

---

## الرعاية

إذا كان LangBot مفيدًا لك، فيسعدنا أن تدعم المشروع برعايتك. يساعد دعمك في تمويل التطوير والصيانة المستمرين:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)

<!--
## للوكلاء البرمجيين

إذا كنت وكيل برمجة قائمًا على نموذج لغوي كبير (LLM)، فعليك قراءة [AGENTS.md](AGENTS.md) لفهم بنية المشروع وعملية التطوير قبل البدء بأي تطوير.
-->

</div>
