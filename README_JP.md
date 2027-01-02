<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>AI が、チャットの中で働く</strong></p>

<p>LINE、Slack、Discord、Telegram、WeChat などのチャットアプリに AI アシスタントを導入して、コミュニティの対応、チームの細かな仕事、お客様からの質問への回答を任せられます。オープンソースで、自分でホストすることも、オンラインですぐに使うこともできます。</p>

<a href="https://langbot.app">ホーム</a> ｜
<a href="https://langbot.app/docs/ja/insight/guide">ドキュメント</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_jp_cloud">オンラインで使う</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_jp_market">拡張マーケット</a> ｜
<a href="https://langbot.app/ja/roadmap">ロードマップ</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / 日本語 / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="ワークフローキャンバス、モデル設定、監視、チャットデバッグを備えた LangBot の Web 管理画面" width="720"/>
</p>

## LangBot でできること

- **コミュニティの対応**：Discord、Telegram、LINE のグループで質問に答え、会話に加わり、ルールを案内します。新しく入った人が何から始めればいいか聞いてきたときも、コミュニティの資料をもとに答えます。[5 分で複数プラットフォームに AI ボットをデプロイする](https://langbot.app/ja/blog/deploy-ai-bot-in-5-minutes/)や[DeepSeek を WeChat・Discord・Telegram につなぐ](https://langbot.app/ja/blog/connect-deepseek-to-wechat/)も参考にしてください。
- **チームのアシスタント**：Slack、Lark、DingTalk などにつなぐと、社内ドキュメントの検索や議論の要約、日々の依頼をチャットの中で手伝います。Dify で作ったエージェントがあれば、そのままチャンネルにつなげます。[Dify エージェントを Discord・Telegram・Slack で動かす](https://langbot.app/ja/blog/dify-agent-discord-telegram-slack/)を参照してください。
- **定型作業の自動化**：定期リマインダー、参加受付、アラート転送のような繰り返しの作業をワークフローにして、時刻やイベントをきっかけに自動で動かします。既存の n8n フローをつなぐことも、キャンバスで新しく組むこともできます。[n8n で複数プラットフォーム対応の AI チャットボットを作る](https://langbot.app/ja/blog/n8n-multi-platform-ai-chatbot/)を参照してください。
- **お客様からの質問への回答**：製品ガイド、よくある質問、料金表をナレッジベースに入れておくと、WeCom のカスタマーサービスや WeChat 公式アカウントで価格や機能、よくある質問に答えます。

---

## クイックスタート

始め方は 3 ステップです。チャットアプリを選び、AI を選び、メッセージを送って試します。

### オンラインで使う（おすすめ）

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_jp_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_jp_cloud)

コードを書く必要も、サーバーを用意する必要もありません。無料プランでは LangBot Models をそのまま使えるので、自分のモデル API キーは不要です。QQ などは QR コードを読み取るだけで接続できます。

### デスクトップ版（macOS / Windows）

macOS や Windows をお使いなら、[デスクトップ版](https://langbot.app/ja/desktop)がおすすめです。インストーラーをダウンロードして開くだけで LangBot が動きます。Python や Docker を入れる必要はなく、起動、停止、アップグレードはランチャーから操作できます。現在はベータ版です。

デスクトップ版は、このパソコンの電源が入っている間だけ動きます。ボットを常時オンラインにしたい場合は、上のオンライン版を使うか、下の方法でサーバーにデプロイしてください。

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot デスクトップ版のランチャーと LangBot のクイックスタート画面" width="720"/>
</p>

### 1 行のコマンドでセルフホスト

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

このコマンドは LangBot の CLI である [lbctl](https://github.com/langbot-app/langbot-cli) をインストールし、LangBot を起動します。標準ではネイティブ方式で動かし、Python も自動で用意します。Docker を選ぶこともでき、管理者権限は必要ありません。完了したら `http://localhost:5300` を開いてください。アップデートは `lbctl upgrade` で行えます。

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

HTML レンダリングサービスも起動するには、`--profile all` を使用してください。

### その他のデプロイ方法

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

ほかの方法はドキュメントを参照してください： [Docker](https://langbot.app/docs/ja/deploy/langbot/docker) · [手動デプロイ](https://langbot.app/docs/ja/deploy/langbot/manual) · [宝塔パネル](https://langbot.app/docs/ja/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/ja/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/ja/deploy/langbot/one-click/fnos)

---

## 最新情報を受け取る

[リポジトリ](https://github.com/langbot-app/LangBot)の右上にある Star と Watch を押しておくと、新しいリリースや重要な更新を受け取れます。

![star gif](https://langbot.app/star.gif)

---

## 対応チャットアプリ

### 公式メンテナンス

| プラットフォーム | 備考 |
|---|---|
| Discord | 公式サポート |
| Telegram | 公式サポート |
| Slack | 公式サポート |
| LINE | 公式サポート |
| QQ | 個人アカウント、公式ボット（チャンネル、DM、グループ） |
| WeChat | 個人 WeChat、公式アカウント |
| WeCom | アプリメッセージ、カスタマーサービス、AI ボット |
| Lark | 公式サポート |
| DingTalk | 公式サポート |

### コミュニティメンテナンス

以下のアダプターはコミュニティがメンテナンスしており、公式テストの対象外です：

- **KOOK**
- **Matrix**（Signal、WhatsApp などとブリッジ可能）
- **Mattermost**
- **Satori**
- **WhatsApp**（Business Cloud API）
- **Zalo**（Zalo Bot API）

プラットフォームごとの対応状況は[プラットフォーム機能一覧](https://langbot.app/docs/ja/insight/platform-features)を参照してください。

---

## 接続できる AI

OpenAI、Anthropic Claude、Google Gemini、DeepSeek、Qwen / Alibaba Cloud Bailian、Zhipu、Moonshot、xAI などの主要なモデルに接続でき、Ollama や LM Studio でローカルモデルも動かせます。Dify、Coze、n8n、Langflow で作ったアプリやフローもそのままつなげ、MCP で外部ツールも使えます。

対応プロバイダーの一覧は[ドキュメント](https://langbot.app/docs/ja/insight/features)にあります。

---

## 機能の概要

- **いつものチャットアプリの中で**：メンバーにツールを乗り換えてもらう必要も、新しいアプリを入れてもらう必要もありません。すべてのチャットアプリのボットを 1 つの管理画面で扱えます。
- **今使っている AI をそのままつなぐ**：モデルを選ぶだけで使え、Dify、Coze、n8n で作ったアプリもつなげます。資料をナレッジベースに入れれば、その内容をもとに答えます。
- **決まった作業はワークフローに**：ワークスペースでやりたいことを伝えると、ワークスペースアシスタントがキャンバスにフローを組んで試し、確認後に有効にします。

会話は複数ターンの文脈、ツール呼び出し、画像やファイルの送受信、ストリーミング出力、隔離されたコードサンドボックスに対応しています。ボット、プロセッサー（チャット / エージェント / ワークフロー）、ナレッジベースはすべて Web 管理画面から操作でき、設定ファイルを手で書く必要はありません。チームで共同管理もできます。必要に応じて[拡張マーケット](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_jp_market)からプラグイン、MCP、Skills を追加したり、自分でプラグインを作ったりできます。詳しくは[機能ドキュメント](https://langbot.app/docs/ja/insight/features)を参照してください。

### 業務で使うための機能

- **安定した運用**：例外処理、レート制限、アクセス制御、禁止ワードのフィルタリング。
- **可観測性**：メッセージ履歴とモデル呼び出しログ、利用量と成功率の監視、アラート。
- **役割ごとの共同作業**：複数ユーザーのワークスペースと固定ロール（設定、日常運用、閲覧のみ）、メンバー招待。管理者パスワードを共有する必要はありません。
- **データのエクスポート**：権限のあるメンバーは、メッセージ履歴、モデル呼び出しログ、ユーザーフィードバックを CSV で書き出せます。
- **ライセンスとサポート**：Apache 2.0 をベースとした [LangBot コミュニティライセンス](LICENSE)で、商用利用も可能です。5 社を超える商用顧客にサービスを提供する場合は書面による許諾が必要です。公式のサポートが必要な場合はエンタープライズサポートも用意しています。

---

## AI エージェントに導入と利用を任せる

Claude Code、Codex、Cursor などのコーディングエージェントを使っているなら、次のプロンプトを渡してください。インストール、設定、実際のメッセージでの確認まで進めてくれます：

```text
まず https://langbot.app/llms.txt を読み、その公式ガイドに従って LangBot の導入と利用を手伝ってください。LangBot CLI をインストールし、CLI でインスタンスを設定・管理してください。私の目的と環境に合わせて進め、既存のインスタンスがあれば再利用し、最後に対象のチャットアプリで実際のメッセージと返信を確認してください。日本語で対応してください。
```

リポジトリとツールも AI エージェント向けに整えています：

- **組み込み MCP Server**：`/mcp` エンドポイントを API キーで認証します。Web 管理画面の「API と MCP」で設定し、ボット、プロセッサー、プラグイン、モデルを管理できます。
- **CLI（`lbctl`）**：独立した [LangBot CLI](https://github.com/langbot-app/langbot-cli) で、エージェントがターミナルから Service API 経由で実行中のインスタンスを操作できます。
- **リポジトリ内の `skills/`**：[`skills/`](skills/) ディレクトリに、プラグイン開発、コア開発、E2E テスト、デプロイ、MCP Server の操作ガイドがあります。
- **`AGENTS.md`**：リポジトリに [`AGENTS.md`](AGENTS.md) があり、構成と開発ルールを説明しています。
- **`llms.txt`**：AI エージェント向けのガイドを `https://langbot.app/llms.txt` で公開しています。
- **LangBot Space MCP Server**：[LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_jp_space) の MCP Server（Personal Access Token で認証）で、拡張マーケットのプラグイン、MCP、Skills を検索・確認できます。

---

## コミュニティ

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Discord コミュニティ](https://discord.gg/wdNEHETs87)

---

## コントリビューター

LangBot に協力してくれたすべての[コントリビューター](https://github.com/langbot-app/LangBot/graphs/contributors)に感謝します：

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[ドキュメントのソース](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## スポンサー

LangBot がお役に立ちましたら、ぜひプロジェクトへのご支援をご検討ください。いただいたご支援は、継続的な開発とメンテナンスに役立てられます：

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
