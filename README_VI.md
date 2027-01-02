<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>AI agent làm việc ngay trong khung chat</strong></p>

<p>Đưa trợ lý AI vào Slack, Discord, Telegram, WeChat, QQ, Lark và các ứng dụng chat khác để chăm sóc cộng đồng, gánh bớt việc lặt vặt cho nhóm và trả lời câu hỏi của khách hàng. Mã nguồn mở: tự cài đặt hoặc dùng trực tuyến.</p>

<a href="https://langbot.app">Trang chủ</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Tài liệu</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_vi_cloud">Dùng trực tuyến</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_vi_market">Chợ tiện ích</a> ｜
<a href="https://langbot.app/en/roadmap">Lộ trình</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / Tiếng Việt / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="Bảng điều khiển web của LangBot với trình soạn workflow, chat gỡ lỗi, giám sát và cài đặt mô hình" width="720"/>
</p>

## LangBot làm được gì

- **Chăm sóc cộng đồng**: Trả lời câu hỏi, tham gia trò chuyện và nhắc nội quy trong nhóm Discord, Telegram hoặc QQ. Khi thành viên mới hỏi nên bắt đầu từ đâu, bot trả lời dựa trên tài liệu của cộng đồng. Xem [triển khai bot AI đa nền tảng trong 5 phút](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) và [kết nối DeepSeek với WeChat, Discord và Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Trợ lý cho nhóm**: Kết nối với Slack, Lark, DingTalk hoặc WeCom để đồng nghiệp tìm tài liệu nội bộ, tóm tắt thảo luận hay xử lý việc hằng ngày ngay trong khung chat. Nếu đã có agent dựng bằng Dify, bạn có thể nối thẳng vào các kênh; xem [chạy Dify Agent trên Discord, Telegram và Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Tự động hóa việc lặp lại**: Biến nhắc việc định kỳ, đăng ký tham gia và chuyển tiếp cảnh báo thành workflow chạy theo giờ hoặc theo sự kiện. Bạn có thể nối các luồng n8n sẵn có hoặc dựng các bước trên canvas của LangBot; xem [xây chatbot với n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Trả lời câu hỏi của khách hàng**: Đưa hướng dẫn sản phẩm, câu hỏi thường gặp và bảng giá vào cơ sở tri thức để bot trả lời các câu hỏi phổ biến trong kênh chăm sóc khách hàng của WeCom hoặc tài khoản chính thức WeChat.

---

## Bắt đầu nhanh

Chỉ cần ba bước: chọn một ứng dụng chat, chọn một AI và gửi một tin nhắn thử.

### LangBot Cloud (khuyên dùng)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_vi_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_vi_cloud)

Không cần viết code hay thuê máy chủ. Gói miễn phí có sẵn LangBot Models nên bạn không cần khóa API riêng, và các nền tảng như QQ chỉ cần quét mã QR để kết nối.

### Ứng dụng máy tính (macOS / Windows)

Nếu bạn dùng macOS hoặc Windows, chúng tôi khuyên dùng [ứng dụng máy tính](https://langbot.app/en/desktop). Tải bộ cài về, mở lên là LangBot chạy. Bạn không cần cài Python hay Docker, và có thể khởi động, dừng, nâng cấp LangBot ngay trong trình khởi chạy. Hiện ứng dụng đang ở bản beta.

Ứng dụng máy tính chỉ chạy khi máy của bạn đang bật. Nếu bot cần trực tuyến suốt ngày đêm, hãy dùng LangBot Cloud ở trên hoặc triển khai lên máy chủ theo các cách bên dưới.

<p align="center">
<img src="res/langbot-desktop.png" alt="Trình khởi chạy LangBot Desktop bên cạnh cửa sổ bắt đầu nhanh của LangBot" width="720"/>
</p>

### Tự cài đặt bằng một lệnh

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Lệnh này cài [lbctl](https://github.com/langbot-app/langbot-cli), công cụ dòng lệnh của LangBot, rồi chạy LangBot theo cách gốc (Python được chuẩn bị tự động) hoặc bằng Docker. Không cần quyền quản trị. Khi xong, mở `http://localhost:5300`. Muốn cập nhật thì chạy `lbctl upgrade`.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Để chạy thêm dịch vụ kết xuất HTML, hãy dùng `--profile all`.

### Cách triển khai khác

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Xem tài liệu: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Thủ công](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Theo dõi cập nhật

Bấm Star và Watch ở góc trên bên phải [kho mã](https://github.com/langbot-app/LangBot) để nhận thông báo về phiên bản mới và các cập nhật.

![star gif](https://langbot.app/star.gif)

---

## Ứng dụng chat được hỗ trợ

### Duy trì chính thức

| Nền tảng | Ghi chú |
|---|---|
| Discord | Hỗ trợ chính thức |
| Telegram | Hỗ trợ chính thức |
| Slack | Hỗ trợ chính thức |
| LINE | Hỗ trợ chính thức |
| QQ | Tài khoản cá nhân và bot chính thức (kênh, tin nhắn riêng, nhóm) |
| WeChat | WeChat cá nhân và tài khoản chính thức |
| WeCom | Tin nhắn ứng dụng, chăm sóc khách hàng, bot AI |
| Lark | Hỗ trợ chính thức |
| DingTalk | Hỗ trợ chính thức |

### Do cộng đồng duy trì

Các adapter sau do cộng đồng duy trì và không nằm trong phạm vi kiểm thử chính thức:

- **KOOK**
- **Matrix** (có thể bắc cầu sang Signal, WhatsApp và nhiều nền tảng khác)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Chi tiết theo từng nền tảng xem tại [Tính năng theo nền tảng](https://langbot.app/docs/en/insight/platform-features).

---

## Kết nối được những AI nào

Kết nối các mô hình đám mây phổ biến như OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot và xAI, hoặc chạy mô hình cục bộ bằng Ollama và LM Studio. Bạn cũng có thể nối các ứng dụng sẵn có trên Dify, Coze, n8n và Langflow, và công cụ bên ngoài qua MCP.

Danh sách đầy đủ các nhà cung cấp có trong [tài liệu](https://langbot.app/docs/en/insight/features).

---

## Tính năng

- **Ngay trong ứng dụng chat mọi người đang dùng**: Không ai phải đổi công cụ hay cài ứng dụng mới, và bạn quản lý mọi ứng dụng chat từ một bảng điều khiển.
- **Dùng AI bạn đã có**: Chọn một mô hình, nối ứng dụng Dify, Coze hoặc n8n sẵn có, hoặc đưa tài liệu của bạn vào cơ sở tri thức.
- **Workflow cho việc lặp lại**: Nói với trợ lý không gian làm việc điều bạn muốn tự động hóa: nó dựng luồng trên canvas, chạy thử và bật lên sau khi bạn xác nhận.

Hội thoại hỗ trợ ngữ cảnh nhiều lượt, gọi công cụ, hình ảnh và tệp, phản hồi dạng streaming và sandbox chạy code tách biệt. Bot, bộ xử lý (Chat / Agent / Workflow) và cơ sở tri thức đều quản lý trên bảng điều khiển web, không phải tự viết tệp cấu hình, và bạn có thể mời đồng nghiệp cùng quản lý. Muốn thêm tính năng, hãy cài plugin, máy chủ MCP và Skills từ [chợ tiện ích](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_vi_market), hoặc tự viết plugin. Xem thêm tại [Tính năng](https://langbot.app/docs/en/insight/features).

### Cho công việc kinh doanh và vận hành nhóm

- **Vận hành ổn định**: Xử lý ngoại lệ, giới hạn tần suất, kiểm soát truy cập và lọc từ ngữ nhạy cảm.
- **Khả năng quan sát**: Lịch sử tin nhắn, nhật ký gọi mô hình, theo dõi mức sử dụng và tỷ lệ thành công, cảnh báo.
- **Cộng tác theo vai trò**: Không gian làm việc nhiều người dùng với vai trò cố định (cấu hình, vận hành hằng ngày, chỉ xem) và lời mời thành viên, không cần chia sẻ mật khẩu quản trị.
- **Xuất dữ liệu**: Thành viên có quyền có thể xuất lịch sử tin nhắn, nhật ký gọi mô hình và phản hồi người dùng ra tệp CSV.
- **Giấy phép và hỗ trợ**: [Giấy phép Cộng đồng LangBot](LICENSE) dựa trên Apache 2.0, cho phép dùng thương mại; cung cấp dịch vụ cho hơn 5 khách hàng thương mại cần có sự cho phép bằng văn bản. Có dịch vụ hỗ trợ doanh nghiệp khi nhóm của bạn cần.

---

## Để AI agent triển khai và quản lý LangBot

Nếu bạn dùng các agent lập trình như Claude Code, Codex hoặc Cursor, hãy sao chép lời nhắc này để agent cài đặt, cấu hình và kiểm tra LangBot giúp bạn:

```text
Hãy đọc https://langbot.app/llms.txt trước và làm theo hướng dẫn chính thức trong đó để giúp tôi triển khai và sử dụng LangBot, cài LangBot CLI, rồi cấu hình và quản lý phiên bản của tôi bằng CLI. Làm theo mục tiêu và môi trường của tôi, dùng lại phiên bản đang có nếu được, và cuối cùng kiểm tra một tin nhắn và câu trả lời thật trên ứng dụng chat mục tiêu. Hãy trả lời tôi bằng tiếng Việt.
```

Kho mã và bộ công cụ cũng có sẵn giao diện cho agent:

- **Máy chủ MCP tích hợp**: Endpoint `/mcp` xác thực bằng khóa API (cấu hình trong **API & MCP** trên bảng điều khiển web) để quản lý bot, bộ xử lý, plugin và mô hình.
- **CLI (`lbctl`)**: [LangBot CLI](https://github.com/langbot-app/langbot-cli) độc lập giúp agent điều khiển phiên bản đang chạy từ terminal qua Service API.
- **`skills/` trong kho mã**: Thư mục [`skills/`](skills/) hướng dẫn phát triển plugin và lõi, kiểm thử đầu cuối, triển khai và sử dụng MCP.
- **`AGENTS.md`**: Có sẵn trong kho mã ([`AGENTS.md`](AGENTS.md)), ghi chú về kiến trúc và quy ước phát triển.
- **`llms.txt`**: Hướng dẫn cho AI agent tại `https://langbot.app/llms.txt`.
- **Máy chủ MCP của LangBot Space**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_vi_space) cung cấp máy chủ MCP (xác thực bằng Personal Access Token) để tìm và xem plugin, máy chủ MCP và Skills trên chợ tiện ích.

---

## Cộng đồng

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Cộng đồng Discord](https://discord.gg/wdNEHETs87)

---

## Người đóng góp

Cảm ơn tất cả [người đóng góp](https://github.com/langbot-app/LangBot/graphs/contributors) đã giúp LangBot tốt hơn:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Mã nguồn tài liệu](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Tài trợ

Nếu LangBot hữu ích với bạn, hãy cân nhắc tài trợ cho dự án. Sự ủng hộ của bạn giúp duy trì việc phát triển và bảo trì lâu dài:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
