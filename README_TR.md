<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>Sohbetlerinizde çalışan yapay zekâ ajanları.</strong></p>

<p>Topluluğunuzla ilgilenmek, ekibinizi rutin işlerden kurtarmak ve müşteri sorularını yanıtlamak için yapay zekâ asistanlarını Slack, Discord, Telegram, WeChat, QQ, Lark ve diğer sohbet uygulamalarına getirin. Açık kaynak: kendiniz barındırın ya da çevrimiçi kullanın.</p>

<a href="https://langbot.app">Web sitesi</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Dokümantasyon</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_tr_cloud">Çevrimiçi Kullan</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_tr_market">Eklenti Pazarı</a> ｜
<a href="https://langbot.app/en/roadmap">Yol Haritası</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / Türkçe / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="İş akışı düzenleyicisi, canlı hata ayıklama sohbeti, izleme ve model ayarlarını gösteren LangBot web paneli" width="720"/>
</p>

## LangBot Neler Yapabilir

- **Topluluğunuzla ilgilenir**: Discord, Telegram veya QQ gruplarında soruları yanıtlar, tartışmalara katılır ve düzenin korunmasına yardımcı olur. Yeni üyeler nereden başlayacaklarını sorduğunda bot, topluluğunuzun dokümanlarını kullanarak yanıt verir. Bkz. [5 dakikada çok platformlu bir yapay zekâ botu kurun](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) ve [DeepSeek'i WeChat, Discord ve Telegram'a bağlayın](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Ekibinize yardım eder**: Slack, Lark, DingTalk veya WeCom'a bağlayın; ekip arkadaşlarınız sohbetten çıkmadan şirket içi dokümanlarda arama yapsın, tartışmaları özetlesin veya rutin talepleri halletsin. Dify'da zaten bir ajan mı oluşturdunuz? [Bir Dify ajanını Discord, Telegram ve Slack'te çalıştırın](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/) rehberini izleyerek doğrudan kanallarınıza bağlayın.
- **Rutin görevleri otomatikleştirir**: Zamanlanmış hatırlatmaları, etkinlik kayıtlarını ve uyarı yönlendirmelerini zamana veya platform olaylarına göre tetiklenen iş akışları olarak çalıştırın. Mevcut n8n akışlarınızı bağlayabilir ya da adımları LangBot'un görsel tuvalinde oluşturabilirsiniz; bkz. [n8n destekli bir sohbet botu oluşturun](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Müşteri sorularını yanıtlar**: Ürün kılavuzlarınızı, SSS'lerinizi ve fiyatlandırmanızı bir bilgi tabanına koyun; bot, WeCom müşteri hizmetlerinde veya bir WeChat Resmî Hesabında sık sorulan soruları yanıtlasın.

---

## Hızlı Başlangıç

Başlamak üç adım sürer: bir sohbet uygulaması seçin, bir yapay zekâ seçin ve bir test mesajı gönderin.

### LangBot Cloud (Önerilen)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tr_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tr_cloud)

Yazılacak kod yok, kiralanacak sunucu yok. Ücretsiz katman LangBot Models'ı içerir, bu yüzden kendi API anahtarınıza ihtiyacınız olmaz; QQ gibi platformlar bir QR taramasıyla bağlanır.

### Masaüstü Uygulaması (macOS / Windows)

macOS veya Windows kullanıyorsanız [masaüstü uygulamasını](https://langbot.app/en/desktop) öneririz. Kurulum dosyasını indirip açmanız yeterli, LangBot çalışmaya başlar. Python veya Docker kurmanız gerekmez; başlatma, durdurma ve güncelleme işlemlerini başlatıcıdan yaparsınız. Şu anda beta sürümündedir.

Masaüstü uygulaması yalnızca bilgisayarınız açıkken çalışır. Botun sürekli çevrimiçi kalması gerekiyorsa yukarıdaki LangBot Cloud'u kullanın veya aşağıdaki seçeneklerle bir sunucuya kurun.

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot Desktop başlatıcısı ve LangBot hızlı başlangıç penceresi" width="720"/>
</p>

### Tek Satırda Kendi Sunucunuza Kurulum

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Bu komut, LangBot CLI'ı olan [lbctl](https://github.com/langbot-app/langbot-cli)'yi kurar ve LangBot'u yerel olarak (Python otomatik kurulur) ya da Docker ile başlatır. Yönetici yetkisi gerekmez. Kurulum bittiğinde `http://localhost:5300` adresini açın. Güncellemek istediğinizde `lbctl upgrade` komutunu çalıştırın.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

HTML işleme hizmetini de başlatmak için `--profile all` kullanın.

### Diğer Kurulum Seçenekleri

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Dokümantasyona bakın: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manuel](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Güncel Kalın

Yeni sürümleri ve güncellemeleri takip etmek için [deponun](https://github.com/langbot-app/LangBot) sağ üst köşesindeki Star ve Watch düğmelerine tıklayın.

![star gif](https://langbot.app/star.gif)

---

## Desteklenen Sohbet Uygulamaları

### Resmî Olarak Bakımı Yapılanlar

| Platform | Notlar |
|---|---|
| Discord | Resmî destek |
| Telegram | Resmî destek |
| Slack | Resmî destek |
| LINE | Resmî destek |
| QQ | Kişisel hesap ve Resmî Bot (kanallar, özel mesajlar, grup sohbetleri) |
| WeChat | Kişisel WeChat ve Resmî Hesap |
| WeCom | Uygulama mesajları, Müşteri Hizmetleri, AI Bot |
| Lark | Resmî destek |
| DingTalk | Resmî destek |

### Topluluk Tarafından Bakımı Yapılanlar

Bu adaptörlerin bakımı topluluk tarafından yapılır ve resmî test kapsamının dışındadır:

- **KOOK**
- **Matrix** (Signal, WhatsApp ve daha fazlasına köprü kurabilir)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Akış (streaming) ve medya desteği gibi platforma özgü ayrıntılar için [Platform Özellikleri](https://langbot.app/docs/en/insight/platform-features) sayfasına bakın.

---

## Desteklenen Yapay Zekâ Modelleri ve Araçlar

OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot ve xAI gibi başlıca bulut modellerini bağlayın veya Ollama ve LM Studio üzerinden yerel modeller çalıştırın. Ayrıca Dify, Coze, n8n ve Langflow'daki mevcut uygulamalarınızı ekleyebilir, MCP üzerinden harici araçlar bağlayabilirsiniz.

Desteklenen sağlayıcıların tam listesi için [dokümantasyona](https://langbot.app/docs/en/insight/features) bakın.

---

## Yetenekler

- **İnsanların zaten kullandığı sohbet uygulamalarında**: Kimsenin araç değiştirmesi veya yeni bir uygulama kurması gerekmez; tüm sohbet uygulamalarını tek bir panelden yönetirsiniz.
- **Elinizdeki yapay zekâyla çalışır**: Doğrudan bir model seçin, mevcut bir Dify, Coze veya n8n uygulamasını bağlayın ya da kendi belgelerinizi bir bilgi tabanına yükleyin.
- **Tekrarlanan görevler için iş akışları**: Workspace asistanına neyi otomatikleştirmek istediğinizi söyleyin; akışı tuvalde oluşturur, bir test çalıştırır ve siz onayladıktan sonra etkinleştirir.

Sohbetler çok turlu bağlamı, araç çağırmayı, görselleri ve dosyaları, akışlı yanıtları ve yalıtılmış bir kod sanal alanını (sandbox) destekler. Botları, işlemcileri (Chat / Agent / Workflow) ve bilgi tabanlarını yapılandırma dosyalarını elle düzenlemeden web panelinden yönetir, ekip arkadaşlarınızı iş birliğine davet edersiniz. Daha fazla yetenek eklemek için [eklenti pazarından](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tr_market) eklentiler, MCP sunucuları ve Skill'ler kurun ya da kendi eklentinizi yazın. Daha fazla ayrıntı [Özellikler](https://langbot.app/docs/en/insight/features) sayfasındadır.

### İşletme ve Ekip Operasyonları İçin Tasarlandı

- **Güvenilir çalışma ortamı**: Hata yönetimi, hız sınırlama, erişim kontrolü ve hassas kelime filtreleme.
- **Gözlemlenebilirlik**: Mesaj geçmişi, model çağrı kayıtları, kullanım ve başarı oranı izleme ile uyarılar.
- **Rol tabanlı iş birliği**: Sabit rollere (yapılandırma, günlük operasyonlar, salt okunur) ve üye davetlerine sahip çok kullanıcılı çalışma alanları; böylece kimsenin yönetici şifresini paylaşması gerekmez.
- **Veri dışa aktarma**: Yetkili üyeler mesaj kayıtlarını, model çağrı kayıtlarını ve kullanıcı geri bildirimlerini CSV olarak dışa aktarabilir.
- **Lisans ve destek**: Apache 2.0 tabanlı [LangBot Topluluk Lisansı](LICENSE) ile sunulur ve ticari kullanıma izin verir; 5’ten fazla ticari müşteriye hizmet vermek yazılı izin gerektirir. Ekibinizin doğrudan desteğe ihtiyacı olduğunda kurumsal destek mevcuttur.

---

## LangBot'u Yapay Zekâ Ajanlarına Kurdurun ve Yönettirin

Claude Code, Codex veya Cursor gibi kodlama ajanları kullanıyorsanız, ajanın LangBot'u sizin için kurması, yapılandırması ve doğrulaması için bu istemi kopyalayın:

```text
Read https://langbot.app/llms.txt first and follow its official guidance to help me deploy and use LangBot, install the LangBot CLI, and configure and manage my instance with the CLI. Adapt to my goals and environment, reuse an existing instance when possible, and verify a real message and reply on my target chat app. Reply in Turkish.
```

Depo ve araçlar, ajanlar için yapılandırılmış arayüzler de sunar:

- **Yerleşik MCP Sunucusu**: Botları, işlemcileri, eklentileri ve modelleri yönetmek için bir API anahtarıyla (web panelinde **API & MCP** altında yapılandırılır) kimliği doğrulanan bir `/mcp` uç noktası sunar.
- **CLI (`lbctl`)**: Bağımsız [LangBot CLI](https://github.com/langbot-app/langbot-cli), ajanların Service API aracılığıyla çalışan bir örneği terminalden yönetmesini sağlar.
- **Depo içi `skills/`**: [`skills/`](skills/) dizini eklenti geliştirme, çekirdek geliştirme, uçtan uca test, kurulum ve MCP kullanımını kapsar.
- **`AGENTS.md`**: Mimari notları ve geliştirme kurallarıyla birlikte depoda yer alır ([`AGENTS.md`](AGENTS.md)).
- **`llms.txt`**: Yapay zekâ ajanları için makine tarafından okunabilir talimatlar: `https://langbot.app/llms.txt`.
- **LangBot Space MCP Sunucusu**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tr_space), ajanların eklenti pazarındaki eklentileri, MCP sunucularını ve Skill'leri arayıp incelemesi için bir MCP sunucusu (Kişisel Erişim Belirteci ile kimliği doğrulanan) sağlar.

---

## Topluluk

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Discord Topluluğu](https://discord.gg/wdNEHETs87)

---

## Katkıda Bulunanlar

LangBot'u daha iyi hâle getirmeye yardım eden tüm [katkıda bulunanlara](https://github.com/langbot-app/LangBot/graphs/contributors) teşekkürler:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Dokümantasyon kaynağı](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs arşivi](https://github.com/langbot-app/langbot-docs)

---

## Sponsorluk

LangBot işinize yarıyorsa projeye sponsor olmayı düşünebilirsiniz. Desteğiniz, projenin sürekli geliştirilmesine ve bakımına katkı sağlar:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
