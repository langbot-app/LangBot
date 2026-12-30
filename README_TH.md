<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>AI Agent ที่ทำงานในแชทของคุณ</strong></p>

<p>นำผู้ช่วย AI เข้าไปใน Slack, Discord, Telegram, WeChat, QQ, Lark และแอปแชทอื่น ๆ ให้ช่วยดูแลคอมมูนิตี้ แบ่งเบางานประจำของทีม และตอบคำถามลูกค้า เป็นโอเพนซอร์ส จะติดตั้งใช้เองหรือใช้ออนไลน์ก็ได้</p>

<a href="https://langbot.app">เว็บไซต์</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">เอกสาร</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_th_cloud">ใช้ออนไลน์</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_th_market">ตลาดส่วนขยาย</a> ｜
<a href="https://langbot.app/en/roadmap">Roadmap</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / ไทย

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="แดชบอร์ดบนเว็บของ LangBot แสดงตัวแก้ไขเวิร์กโฟลว์ แชทสำหรับดีบัก การมอนิเตอร์ และการตั้งค่าโมเดล" width="720"/>
</p>

## LangBot ทำอะไรได้บ้าง

- **ดูแลคอมมูนิตี้**: ตอบคำถาม ร่วมพูดคุย และช่วยดูแลความเรียบร้อยในกลุ่ม Discord, Telegram หรือ QQ เมื่อสมาชิกใหม่ถามว่าควรเริ่มตรงไหน บอตจะตอบโดยอ้างอิงเอกสารของคอมมูนิตี้ ดู[วิธี Deploy บอต AI หลายแพลตฟอร์มใน 5 นาที](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) และ[การเชื่อมต่อ DeepSeek กับ WeChat, Discord และ Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/)
- **ช่วยงานทีม**: เชื่อมต่อกับ Slack, Lark, DingTalk หรือ WeCom ให้เพื่อนร่วมทีมค้นเอกสารภายใน สรุปบทสนทนา หรือจัดการคำขอประจำได้จากในแชท ถ้ามี Agent ที่สร้างด้วย Dify อยู่แล้ว ก็ต่อเข้าช่องแชทได้เลย ดู[การรัน Dify Agent บน Discord, Telegram และ Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/)
- **ทำงานประจำอัตโนมัติ**: ใช้เวิร์กโฟลว์ส่งการแจ้งเตือนตามกำหนด รับลงทะเบียนกิจกรรม และส่งต่อ Alert โดยเริ่มทำงานตามเวลาหรือตาม Event ของแพลตฟอร์ม จะเชื่อมกับ Flow ของ n8n ที่มีอยู่ หรือสร้างขั้นตอนบน Canvas ของ LangBot ก็ได้ ดู[การสร้างแชทบอตด้วย n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/)
- **ตอบคำถามลูกค้า**: ใส่คู่มือสินค้า คำถามที่พบบ่อย และราคาลงในฐานความรู้ บอตจะตอบคำถามทั่วไปใน WeCom Customer Service หรือ WeChat Official Account ให้

---

## เริ่มต้นใช้งาน

เริ่มได้ใน 3 ขั้นตอน คือเลือกแอปแชท เลือก AI แล้วส่งข้อความทดสอบ

### LangBot Cloud (แนะนำ)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_th_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_th_cloud)

ไม่ต้องเขียนโค้ดและไม่ต้องเช่าเซิร์ฟเวอร์ แพ็กเกจฟรีมี LangBot Models มาให้ จึงไม่ต้องใช้ API key ของตัวเอง ส่วนแพลตฟอร์มอย่าง QQ เชื่อมต่อได้ด้วยการสแกน QR

### แอปเดสก์ท็อป (macOS / Windows)

สำหรับ macOS หรือ Windows เราแนะนำ[แอปเดสก์ท็อป](https://langbot.app/en/desktop) ดาวน์โหลดตัวติดตั้งแล้วเปิดขึ้นมา LangBot ก็พร้อมทำงาน ไม่ต้องติดตั้ง Python หรือ Docker และสั่งเริ่ม หยุด หรืออัปเกรด LangBot ได้จาก Launcher ตอนนี้ยังเป็นรุ่น Beta

แอปเดสก์ท็อปทำงานเฉพาะตอนที่เครื่องเปิดอยู่ ถ้าต้องการให้บอตออนไลน์ตลอด 24 ชั่วโมง ให้ใช้ LangBot Cloud ด้านบน หรือ Deploy ขึ้นเซิร์ฟเวอร์ตามวิธีด้านล่าง

<p align="center">
<img src="res/langbot-desktop.png" alt="Launcher ของ LangBot Desktop คู่กับหน้าต่างเริ่มต้นใช้งานของ LangBot" width="720"/>
</p>

### ติดตั้งเองด้วยคำสั่งเดียว

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

คำสั่งนี้จะติดตั้ง [lbctl](https://github.com/langbot-app/langbot-cli) ซึ่งเป็น CLI ของ LangBot แล้วรัน LangBot แบบ Native (ตั้งค่า Python ให้อัตโนมัติ) หรือด้วย Docker ไม่ต้องใช้สิทธิ์ผู้ดูแลระบบ เสร็จแล้วเปิด `http://localhost:5300` และเมื่อต้องการอัปเดตให้รัน `lbctl upgrade`

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

ถ้าต้องการ HTML renderer ด้วย ให้ใช้ `--profile all` แทน

### วิธี Deploy อื่น ๆ

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

ดูเอกสารสำหรับ [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [ติดตั้งแบบ Manual](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## ติดตามข่าวสาร

กด Star และ Watch ที่มุมขวาบนของ [Repository](https://github.com/langbot-app/LangBot) เพื่อติดตามรุ่นใหม่และการอัปเดต

![star gif](https://langbot.app/star.gif)

---

## แอปแชทที่รองรับ

### ดูแลโดยทีมงาน

| แพลตฟอร์ม | หมายเหตุ |
|---|---|
| Discord | รองรับอย่างเป็นทางการ |
| Telegram | รองรับอย่างเป็นทางการ |
| Slack | รองรับอย่างเป็นทางการ |
| LINE | รองรับอย่างเป็นทางการ |
| QQ | บัญชีส่วนตัวและ Official Bot (ช่อง, ข้อความส่วนตัว, แชทกลุ่ม) |
| WeChat | WeChat ส่วนตัวและ Official Account |
| WeCom | ข้อความแอป, Customer Service, AI Bot |
| Lark | รองรับอย่างเป็นทางการ |
| DingTalk | รองรับอย่างเป็นทางการ |

### ดูแลโดยคอมมูนิตี้

Adapter เหล่านี้คอมมูนิตี้เป็นผู้ดูแล และไม่อยู่ในขอบเขตการทดสอบอย่างเป็นทางการ

- **KOOK**
- **Matrix** (Bridge ไปยัง Signal, WhatsApp และอื่น ๆ ได้)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

รายละเอียดของแต่ละแพลตฟอร์ม เช่น การรองรับ Streaming และสื่อ ดูที่[ฟีเจอร์ตามแพลตฟอร์ม](https://langbot.app/docs/en/insight/platform-features)

---

## โมเดล AI และเครื่องมือที่รองรับ

เชื่อมต่อโมเดลบนคลาวด์รายใหญ่ได้ เช่น OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot และ xAI หรือรันโมเดลในเครื่องผ่าน Ollama และ LM Studio นอกจากนี้ยังต่อแอปที่มีอยู่แล้วจาก Dify, Coze, n8n และ Langflow และเชื่อมเครื่องมือภายนอกผ่าน MCP ได้

ดูรายชื่อผู้ให้บริการที่รองรับทั้งหมดใน[เอกสาร](https://langbot.app/docs/en/insight/features)

---

## ความสามารถ

- **อยู่ในแอปแชทที่ใช้กันอยู่แล้ว**: ไม่ต้องเปลี่ยนเครื่องมือหรือติดตั้งแอปใหม่ และจัดการแอปแชททั้งหมดได้จากแดชบอร์ดเดียว
- **ใช้กับ AI ที่มีอยู่**: เลือกโมเดลเอง ต่อแอป Dify, Coze หรือ n8n ที่มีอยู่ หรือโหลดเอกสารของคุณเข้าฐานความรู้
- **เวิร์กโฟลว์สำหรับงานที่ทำซ้ำ**: บอกผู้ช่วยพื้นที่ทำงานว่าอยากให้งานอะไรเป็นอัตโนมัติ ผู้ช่วยจะสร้าง Flow บน Canvas ทดลองรัน แล้วเปิดใช้งานหลังจากคุณยืนยัน

บทสนทนารองรับ Context หลายรอบ การเรียกใช้เครื่องมือ รูปภาพและไฟล์ การตอบแบบ Streaming และ Sandbox แยกต่างหากสำหรับรันโค้ด คุณจัดการบอต ตัวประมวลผล (Chat / Agent / Workflow) และฐานความรู้ได้จากแดชบอร์ดบนเว็บโดยไม่ต้องแก้ไฟล์ Config เอง และเชิญเพื่อนร่วมทีมมาทำงานร่วมกันได้ หากต้องการความสามารถเพิ่ม ให้ติดตั้งปลั๊กอิน, MCP Server และ Skills จาก[ตลาดส่วนขยาย](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_th_market) หรือเขียนปลั๊กอินเอง ดูรายละเอียดที่[ฟีเจอร์](https://langbot.app/docs/en/insight/features)

### สำหรับธุรกิจและการทำงานเป็นทีม

- **Runtime ที่เสถียร**: จัดการ Exception, ทำ Rate limiting, ควบคุมการเข้าถึง และกรองคำต้องห้าม
- **Observability**: ประวัติข้อความ, Log การเรียกโมเดล, การมอนิเตอร์ปริมาณการใช้และอัตราความสำเร็จ และการแจ้งเตือน
- **ทำงานร่วมกันตามบทบาท**: พื้นที่ทำงานหลายผู้ใช้ มีบทบาทแบบกำหนดไว้ตายตัว (ตั้งค่า ปฏิบัติงานประจำวัน อ่านอย่างเดียว) และเชิญสมาชิกได้ จึงไม่ต้องแชร์รหัสผ่านผู้ดูแลระบบ
- **ส่งออกข้อมูล**: สมาชิกที่ได้รับสิทธิ์ส่งออกประวัติข้อความ, Log การเรียกโมเดล และความคิดเห็นจากผู้ใช้เป็น CSV ได้
- **โอเพนซอร์สและการสนับสนุน**: ใช้สัญญาอนุญาต Apache 2.0 ซึ่งใช้เชิงพาณิชย์ได้ และมีบริการสนับสนุนระดับองค์กรเมื่อทีมต้องการความช่วยเหลือโดยตรง

---

## ให้ AI Agent ช่วย Deploy และจัดการ LangBot

ถ้าคุณใช้ Coding Agent อย่าง Claude Code, Codex หรือ Cursor ให้คัดลอก Prompt นี้ไปให้ Agent แล้ว Agent จะติดตั้ง ตั้งค่า และตรวจสอบ LangBot ให้

```text
Read https://langbot.app/llms.txt first and follow its official guidance to help me deploy and use LangBot, install the LangBot CLI, and configure and manage my instance with the CLI. Adapt to my goals and environment, reuse an existing instance when possible, and verify a real message and reply on my target chat app. Reply in Thai.
```

Repository และเครื่องมือต่าง ๆ ยังมี Interface สำหรับ Agent ด้วย

- **MCP Server ในตัว**: มี Endpoint `/mcp` ที่ยืนยันตัวตนด้วย API key (ตั้งค่าได้ที่ **การเชื่อมต่อ API** ในแดชบอร์ด) สำหรับจัดการบอต ตัวประมวลผล ปลั๊กอิน และโมเดล
- **CLI (`lbctl`)**: [LangBot CLI](https://github.com/langbot-app/langbot-cli) เป็นโปรแกรมแยกต่างหาก ให้ Agent ควบคุม Instance ที่รันอยู่จาก Terminal ผ่าน Service API
- **`skills/` ใน Repository**: ไดเรกทอรี [`skills/`](skills/) ครอบคลุมการพัฒนาปลั๊กอิน การพัฒนา Core การทดสอบแบบ End-to-end การ Deploy และการใช้ MCP
- **`AGENTS.md`**: อยู่ใน Repository ([`AGENTS.md`](AGENTS.md)) มีคำอธิบาย Architecture และข้อตกลงในการพัฒนา
- **`llms.txt`**: คำแนะนำสำหรับ AI Agent ในรูปแบบที่โปรแกรมอ่านได้ อยู่ที่ `https://langbot.app/llms.txt`
- **MCP Server ของ LangBot Space**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_th_space) มี MCP Server (ยืนยันตัวตนด้วย Personal Access Token) ให้ Agent ค้นหาและดูรายละเอียดปลั๊กอิน, MCP Server และ Skills ในตลาดส่วนขยาย

---

## คอมมูนิตี้

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [คอมมูนิตี้บน Discord](https://discord.gg/wdNEHETs87)

---

## ผู้ร่วมพัฒนา

ขอบคุณ[ผู้ร่วมพัฒนา](https://github.com/langbot-app/LangBot/graphs/contributors)ทุกคนที่ช่วยทำให้ LangBot ดีขึ้น

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[ซอร์สของเอกสาร](https://github.com/langbot-app/LangBot/tree/master/docs) · [คลังเก่า langbot-docs](https://github.com/langbot-app/langbot-docs)

---

## สนับสนุนโครงการ

หาก LangBot มีประโยชน์กับคุณ ขอเชิญร่วมสนับสนุนโครงการ เงินสนับสนุนของคุณจะช่วยเป็นทุนให้พัฒนาและดูแลโครงการต่อไป

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)

<!--
## For Code Agents

If you're a code agent based on LLM, you should read [AGENTS.md](AGENTS.md) to understand the project structure and development process before you start any development.
-->
