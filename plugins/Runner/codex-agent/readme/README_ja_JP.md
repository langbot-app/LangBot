# Codex Agent

## 概要

Codex CLI を LangBot Runner として実行します。

## スケジュール実行

Core のスケジューラーから `schedule.triggered` を受けると、Runner は依頼内容と依頼元をユーザーレベルのデータとしてこのターンに渡します。ツールや権限は追加されません。内部タスクでは成果だけを返すよう求めます。スケジューラーが無応答を許可した場合のみ、モデルに `[NO_REPLY]` を案内します。無人実行の前に実行アカウントと作業ディレクトリを確認してください。ローカルスレッド管理は承認済みの個人チャット専用で、スケジュール実行には対応していません。

この版には `langbot-plugin>=0.7.37,<0.8` が必要です。Core、Plugin Runtime、SDK は同じチェックアウトのものを使ってください。SDK のバージョンが合わない場合、Runtime は Runner の読み込み前にパッケージを拒否します。参考情報は信頼できないデータとして今回のユーザー入力に含まれます。外部クライアントが会話履歴に保存する場合があるため、履歴を共有できない参加者には別々のセッションを使用してください。

## パッケージ情報

- **Runner ID**: `plugin:langbot-team/CodexAgent/default`
- **バージョン**: `0.1.25`
- **リポジトリ**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/codex-agent](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/codex-agent)

## 主な機能

- **有効**: `streaming`, `tool calling`, `knowledge retrieval`, `steering`
- **未宣言**: `multimodal input`, `interrupt`

## 設定

| フィールド | 型 | 必須 | 既定値 |
| --- | --- | --- | --- |
| `daemon-enabled` | `boolean` | いいえ | false |
| `daemon-host` | `string` | いいえ | `127.0.0.1` |
| `daemon-port` | `integer` | いいえ | `8768` |
| `daemon-token` | `secret` | いいえ | 空 |
| `location` | `select` | はい | `local` |
| `workspace` | `string` | いいえ | 空 |
| `advanced-settings` | `boolean` | いいえ | false |
| `command` | `string` | いいえ | `codex` |
| `args-json` | `string` | いいえ | `[]` |
| `env-json` | `string` | いいえ | `{}` |
| `ssh-target` | `string` | いいえ | 空 |
| `ssh-port` | `integer` | いいえ | `22` |
| `daemon-id` | `string` | いいえ | 空 |
| `timeout` | `integer` | いいえ | `300` |
| `streaming` | `boolean` | いいえ | true |
| `reuse-session` | `boolean` | いいえ | true |
| `desktop-owners-json` | `string` | いいえ | `""` |
| `desktop-queue` | `boolean` | いいえ | false |
| `approval-policy` | `select` | いいえ | `never` |
| `sandbox-mode` | `select` | いいえ | `danger-full-access` |
| `knowledge-bases` | `knowledge-base-multi-selector` | いいえ | `[]` |
| `langbot-assets-enabled` | `boolean` | いいえ | true |
| `mcp-bridge-transport` | `select` | いいえ | `auto` |
| `mcp-servers-json` | `string` | いいえ | `[]` |

## Host 権限

- **`tools`**: `detail`, `call`
- **`knowledge_bases`**: `retrieve`
- **`history`**: `page`

## インストールと使用方法

1. LangBot プラグインマーケットからこのプラグインをインストールします。
2. Pipeline の Runner セレクターで下記 Runner ID を選択します。
3. 設定表に従って接続情報を入力し、機密値は管理画面の secret フィールドに保存します。

## セキュリティと制約

- デフォルト設定は Codex を `approvalPolicy=never`、`sandbox=danger-full-access` で起動し、対話型の承認を待ちません。この設定は、信頼できるワークスペースと権限を制限した OS アカウントでのみ使用してください。
- Runner が利用できるのは、現在の実行で許可された LangBot リソースだけです。
- 外部サービスの可用性、モデル機能、レート制限は各プラットフォームに依存します。
- 高度な動作と製品固有の制約は、ルートの中国語 README または英語版 README_en_US.md を参照してください。


> Shared runtime / daemon upgrade: [required setup and safety contract](../README.md#shared-worker-candidate--daemon-upgrade). Shared 模式必须配置独立强 token 和端口；默认本地工作目录为 `/data/workspace`。请同时升级 daemon.py 与完整 pkg 目录；旧客户端不兼容。

## 個人チャットでローカルスレッドを再開する

専用のローカル環境で、所有者本人だけに許可してください。指定したアカウントから作業ディレクトリ外のプロジェクトにもアクセスできます。ボットの許可リストを有効にし、メッセージの集約を無効にします。

セッション再利用を有効にし、モデルを空欄、推論の強度・サンドボックス・承認を `inherit` に設定します。LangBot リソースと追加の MCP サーバーを無効にします。`desktop-owners-json` にボット UUID と送信者 ID の対応を `{"bot-uuid":"sender-id"}` の形式で指定します。空欄で無効になります。

`/sessions` で検索し、30 分以内に `/resume 2` で選択します。`/current` で確認し、`/back` で戻り、`/codex new` で次のメッセージから新規スレッドを開始します。`/models`、`/codex model`、`/effort high`、`/fast off` で設定を確認・変更できます。同じスレッドの設定は端末間で共有されます。`desktop-queue` を有効にすると、スレッドを開いているクライアントの権限で通常のメッセージを処理できます。結果が不明な場合は再送前に元のスレッドを確認してください。
