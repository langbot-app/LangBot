<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>चैट ऐप्स में काम करने वाले AI एजेंट।</strong></p>

<p>AI सहायकों को Slack, Discord, Telegram, WeChat, QQ, Lark और अन्य चैट ऐप्स में लाएँ, ताकि वे आपके समुदाय की देखभाल करें, आपकी टीम का नियमित काम संभालें और ग्राहकों के सवालों के जवाब दें। ओपन सोर्स: खुद होस्ट करें या ऑनलाइन उपयोग करें।</p>

<a href="https://langbot.app">वेबसाइट</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">दस्तावेज़</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_hi_cloud">ऑनलाइन उपयोग करें</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_hi_market">एक्सटेंशन मार्केटप्लेस</a> ｜
<a href="https://langbot.app/en/roadmap">रोडमैप</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / हिन्दी / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="LangBot वेब डैशबोर्ड, जिसमें वर्कफ़्लो एडिटर, लाइव डीबग चैट, मॉनिटरिंग और मॉडल सेटिंग्स दिख रही हैं" width="720"/>
</p>

## LangBot क्या कर सकता है

- **आपके समुदाय की देखभाल**: Discord, Telegram या QQ समूहों में सवालों के जवाब दें, चर्चाओं में शामिल हों और व्यवस्था बनाए रखने में मदद करें। जब नए सदस्य पूछते हैं कि शुरुआत कहाँ से करें, तो बॉट आपके समुदाय के दस्तावेज़ों के आधार पर जवाब देता है। देखें [5 मिनट में मल्टी-प्लेटफ़ॉर्म AI बॉट डिप्लॉय करें](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) और [DeepSeek को WeChat, Discord और Telegram से जोड़ें](https://langbot.app/en/blog/connect-deepseek-to-wechat/)।
- **आपकी टीम की मदद**: Slack, Lark, DingTalk या WeCom से जोड़ें, ताकि टीम के सदस्य चैट के अंदर ही आंतरिक दस्तावेज़ खोज सकें, चर्चाओं का सारांश बना सकें या नियमित अनुरोध संभाल सकें। क्या आपने Dify में पहले से कोई एजेंट बनाया है? [Dify Agent को Discord, Telegram और Slack में चलाएँ](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/) का पालन करके उसे सीधे अपने चैनलों से जोड़ें।
- **नियमित कामों का स्वचालन**: समय या प्लेटफ़ॉर्म इवेंट से शुरू होने वाले वर्कफ़्लो के रूप में निर्धारित रिमाइंडर, इवेंट पंजीकरण और अलर्ट फ़ॉरवर्डिंग चलाएँ। आप मौजूदा n8n फ़्लो जोड़ सकते हैं या LangBot के विज़ुअल कैनवास पर चरण बना सकते हैं; देखें [n8n-संचालित चैटबॉट बनाएँ](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/)।
- **ग्राहकों के सवालों के जवाब**: अपने उत्पाद गाइड, FAQ और मूल्य जानकारी को नॉलेज बेस में डालें, ताकि बॉट WeCom ग्राहक सेवा या WeChat Official Account में सामान्य सवालों के जवाब दे सके।

---

## त्वरित शुरुआत

शुरुआत करने में तीन चरण लगते हैं: एक चैट ऐप चुनें, एक AI चुनें, और एक टेस्ट संदेश भेजें।

### LangBot Cloud (अनुशंसित)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_hi_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_hi_cloud)

कोई कोड नहीं लिखना है और कोई सर्वर किराए पर नहीं लेना है। मुफ़्त टियर में LangBot Models शामिल हैं, इसलिए आपको अपनी API कुंजी की ज़रूरत नहीं है, और QQ जैसे प्लेटफ़ॉर्म QR स्कैन से जुड़ जाते हैं।

### डेस्कटॉप ऐप (macOS / Windows)

macOS या Windows पर हम [डेस्कटॉप ऐप](https://langbot.app/en/desktop) की सलाह देते हैं। इंस्टॉलर डाउनलोड करें, खोलें, और LangBot चलने लगेगा। आपको Python या Docker इंस्टॉल करने की ज़रूरत नहीं है, और आप लॉन्चर से LangBot शुरू, बंद और अपग्रेड कर सकते हैं। यह वर्तमान में बीटा में है।

डेस्कटॉप ऐप केवल तभी चलता है जब आपका कंप्यूटर चालू हो। चौबीसों घंटे ऑनलाइन रहने वाले बॉट के लिए ऊपर दिया गया LangBot Cloud उपयोग करें या नीचे दिए गए विकल्पों से सर्वर पर डिप्लॉय करें।

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot त्वरित शुरुआत विंडो के बगल में LangBot Desktop लॉन्चर" width="720"/>
</p>

### एक-लाइन सेल्फ़-होस्टिंग

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

यह [lbctl](https://github.com/langbot-app/langbot-cli), यानी LangBot CLI, इंस्टॉल करता है और LangBot को नेटिव रूप से (Python अपने आप सेट हो जाता है) या Docker के साथ शुरू करता है। एडमिन अधिकारों की ज़रूरत नहीं है। पूरा होने पर `http://localhost:5300` खोलें। जब भी अपडेट करना हो, `lbctl upgrade` चलाएँ।

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

HTML रेंडरर शामिल करने के लिए इसके बजाय `--profile all` उपयोग करें।

### अन्य डिप्लॉयमेंट विकल्प

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

दस्तावेज़ देखें: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manual](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## अपडेट रहें

नए रिलीज़ और अपडेट की जानकारी पाने के लिए [रिपॉज़िटरी](https://github.com/langbot-app/LangBot) के ऊपरी-दाएँ कोने में Star और Watch पर क्लिक करें।

![star gif](https://langbot.app/star.gif)

---

## समर्थित चैट ऐप्स

### आधिकारिक रूप से अनुरक्षित

| प्लेटफ़ॉर्म | नोट्स |
|---|---|
| Discord | आधिकारिक समर्थन |
| Telegram | आधिकारिक समर्थन |
| Slack | आधिकारिक समर्थन |
| LINE | आधिकारिक समर्थन |
| QQ | व्यक्तिगत खाता और Official Bot (चैनल, DM, समूह चैट) |
| WeChat | व्यक्तिगत WeChat और Official Account |
| WeCom | ऐप संदेश, ग्राहक सेवा, AI Bot |
| Lark | आधिकारिक समर्थन |
| DingTalk | आधिकारिक समर्थन |

### समुदाय द्वारा अनुरक्षित

ये एडैप्टर समुदाय द्वारा अनुरक्षित हैं और आधिकारिक परीक्षण कवरेज से बाहर हैं:

- **KOOK**
- **Matrix** (Signal, WhatsApp और अन्य से ब्रिज कर सकता है)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

स्ट्रीमिंग और मीडिया समर्थन जैसे प्रति-प्लेटफ़ॉर्म विवरण के लिए [Platform Features](https://langbot.app/docs/en/insight/platform-features) देखें।

---

## समर्थित AI मॉडल और टूल

OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot और xAI सहित प्रमुख क्लाउड मॉडल जोड़ें, या Ollama और LM Studio के माध्यम से स्थानीय मॉडल चलाएँ। आप Dify, Coze, n8n और Langflow से मौजूदा ऐप्स भी जोड़ सकते हैं, और MCP के माध्यम से बाहरी टूल कनेक्ट कर सकते हैं।

समर्थित प्रदाताओं की पूरी सूची [दस्तावेज़](https://langbot.app/docs/en/insight/features) में देखें।

---

## क्षमताएँ

- **उन चैट ऐप्स में जिन्हें लोग पहले से उपयोग करते हैं**: किसी को टूल बदलने या नया ऐप इंस्टॉल करने की ज़रूरत नहीं है, और आप सभी चैट ऐप्स एक ही डैशबोर्ड से प्रबंधित करते हैं।
- **आपके मौजूदा AI के साथ काम करता है**: सीधे कोई मॉडल चुनें, मौजूदा Dify, Coze या n8n ऐप जोड़ें, या अपने दस्तावेज़ नॉलेज बेस में लोड करें।
- **दोहराए जाने वाले कामों के लिए वर्कफ़्लो**: Workspace सहायक को बताएँ कि आप क्या स्वचालित करना चाहते हैं, और यह कैनवास पर फ़्लो बनाता है, टेस्ट चलाता है और आपके पुष्टि करने के बाद उसे सक्षम करता है।

बातचीत में मल्टी-टर्न संदर्भ, टूल कॉलिंग, छवियाँ और फ़ाइलें, स्ट्रीमिंग प्रतिक्रियाएँ और एक अलग कोड सैंडबॉक्स समर्थित हैं। आप कॉन्फ़िग फ़ाइलों को हाथ से संपादित किए बिना वेब डैशबोर्ड से बॉट, प्रोसेसर (Chat / Agent / Workflow) और नॉलेज बेस प्रबंधित करते हैं, और टीम के सदस्यों को सहयोग के लिए आमंत्रित करते हैं। अधिक क्षमताएँ जोड़ने के लिए [एक्सटेंशन मार्केटप्लेस](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_hi_market) से प्लगइन, MCP सर्वर और Skills इंस्टॉल करें, या अपना प्लगइन लिखें। अधिक विवरण [Features](https://langbot.app/docs/en/insight/features) में हैं।

### व्यवसाय और टीम संचालन के लिए बनाया गया

- **विश्वसनीय रनटाइम**: अपवाद प्रबंधन, दर सीमा, पहुँच नियंत्रण और संवेदनशील-शब्द फ़िल्टरिंग।
- **अवलोकन क्षमता**: संदेश इतिहास, मॉडल कॉल लॉग, उपयोग और सफलता-दर मॉनिटरिंग, और अलर्ट।
- **भूमिका-आधारित सहयोग**: निश्चित भूमिकाओं (कॉन्फ़िगरेशन, दैनिक संचालन, केवल-पढ़ना) और सदस्य आमंत्रणों के साथ मल्टी-यूज़र वर्कस्पेस, ताकि किसी को एडमिन पासवर्ड साझा न करना पड़े।
- **डेटा निर्यात**: अधिकृत सदस्य संदेश रिकॉर्ड, मॉडल कॉल लॉग और उपयोगकर्ता प्रतिक्रिया CSV में निर्यात कर सकते हैं।
- **लाइसेंस और समर्थन**: Apache 2.0 पर आधारित [LangBot सामुदायिक लाइसेंस](LICENSE) के तहत उपलब्ध, वाणिज्यिक उपयोग की अनुमति है; 5 से अधिक वाणिज्यिक ग्राहकों को सेवा देने के लिए लिखित अनुमति आवश्यक है। जब आपकी टीम को सीधे समर्थन की ज़रूरत हो तो एंटरप्राइज़ सपोर्ट उपलब्ध है।

---

## AI एजेंटों को LangBot डिप्लॉय और प्रबंधित करने दें

यदि आप Claude Code, Codex या Cursor जैसे कोडिंग एजेंट उपयोग करते हैं, तो यह प्रॉम्प्ट कॉपी करें ताकि एजेंट आपके लिए LangBot इंस्टॉल, कॉन्फ़िगर और सत्यापित कर सके:

```text
Read https://langbot.app/llms.txt first and follow its official guidance to help me deploy and use LangBot, install the LangBot CLI, and configure and manage my instance with the CLI. Adapt to my goals and environment, reuse an existing instance when possible, and verify a real message and reply on my target chat app. Reply in English.
```

रिपॉज़िटरी और टूलिंग एजेंटों के लिए संरचित इंटरफ़ेस भी प्रदान करते हैं:

- **अंतर्निहित MCP सर्वर**: बॉट, प्रोसेसर, प्लगइन और मॉडल प्रबंधित करने के लिए API कुंजी से प्रमाणित `/mcp` एंडपॉइंट प्रदान करता है (वेब डैशबोर्ड में **API & MCP** के अंतर्गत कॉन्फ़िगर किया जाता है)।
- **CLI (`lbctl`)**: स्वतंत्र [LangBot CLI](https://github.com/langbot-app/langbot-cli) एजेंटों को Service API के माध्यम से टर्मिनल से चल रहे इंस्टेंस को संचालित करने देता है।
- **रिपो में `skills/`**: [`skills/`](skills/) निर्देशिका प्लगइन विकास, कोर विकास, एंड-टू-एंड परीक्षण, डिप्लॉयमेंट और MCP उपयोग को कवर करती है।
- **`AGENTS.md`**: रिपॉज़िटरी में शामिल है ([`AGENTS.md`](AGENTS.md)), जिसमें आर्किटेक्चर नोट्स और विकास परंपराएँ हैं।
- **`llms.txt`**: `https://langbot.app/llms.txt` पर AI एजेंटों के लिए मशीन-पठनीय निर्देश।
- **LangBot Space MCP सर्वर**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_hi_space) एक MCP सर्वर प्रदान करता है (Personal Access Token से प्रमाणित) ताकि एजेंट एक्सटेंशन मार्केटप्लेस में प्लगइन, MCP सर्वर और Skills खोज और जाँच सकें।

---

## समुदाय

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Discord समुदाय](https://discord.gg/wdNEHETs87)

---

## योगदानकर्ता

LangBot को बेहतर बनाने में मदद करने वाले सभी [योगदानकर्ताओं](https://github.com/langbot-app/LangBot/graphs/contributors) का धन्यवाद:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[दस्तावेज़ स्रोत](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs संग्रह](https://github.com/langbot-app/langbot-docs)

---

## प्रायोजन

यदि LangBot आपके लिए उपयोगी है, तो कृपया इस प्रोजेक्ट को प्रायोजित करने पर विचार करें। आपका सहयोग इसके निरंतर विकास और रखरखाव में मदद करता है:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)

<!--
## For Code Agents

If you're a code agent based on LLM, you should read [AGENTS.md](AGENTS.md) to understand the project structure and development process before you start any development.
-->
