# ACP Runner

## 概要

Agent Client Protocol 対応のコーディングエージェントを LangBot Runner として実行します。

## スケジュール実行

Core のスケジューラーから `schedule.triggered` を受けると、Runner は依頼内容と依頼元をユーザーレベルのデータとしてこのターンに渡します。ツールや権限は追加されません。内部タスクでは成果だけを返すよう求めます。スケジューラーが無応答を許可した場合のみ、モデルに `[NO_REPLY]` を案内します。無人実行の前に実行アカウントと作業ディレクトリを確認してください。

この版には `langbot-plugin>=0.7.37,<0.8` が必要です。Core、Plugin Runtime、SDK は同じチェックアウトのものを使ってください。SDK のバージョンが合わない場合、Runtime は Runner の読み込み前にパッケージを拒否します。参考情報は信頼できないデータとして今回のユーザー入力に含まれます。外部クライアントが会話履歴に保存する場合があるため、履歴を共有できない参加者には別々のセッションを使用してください。

参考情報を含む場合、ACP は `!switch` の選択を使わず、現在のホスト会話に紐づくセッションを再開するか、新規作成します。通常実行で毎回新規作成するには `reuse-session=false` を設定します。チェックポイントからの復旧は元の実行の復旧ルールに従います。

## パッケージ情報

- **Runner ID**: `plugin:langbot-team/ACPAgentRunner/default`
- **バージョン**: `0.1.24`
- **リポジトリ**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/acp-agent-runner](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/acp-agent-runner)

## 主な機能

- **有効**: `streaming`, `tool calling`, `knowledge retrieval`, `multimodal input`, `steering`
- **未宣言**: `interrupt`

## 設定

| フィールド | 型 | 必須 | 既定値 |
| --- | --- | --- | --- |
| `daemon-enabled` | `boolean` | いいえ | false |
| `daemon-host` | `string` | いいえ | `127.0.0.1` |
| `daemon-port` | `integer` | いいえ | `8766` |
| `daemon-token` | `secret` | いいえ | 空 |
| `provider` | `select` | はい | `claude-code` |
| `location` | `select` | はい | `local` |
| `workspace` | `string` | いいえ | 空 |
| `advanced-settings` | `boolean` | いいえ | false |
| `ssh-target` | `string` | いいえ | 空 |
| `daemon-id` | `string` | いいえ | 空 |
| `daemon-connect-timeout` | `integer` | いいえ | `30` |
| `ssh-port` | `integer` | いいえ | `22` |
| `ssh-identity-file` | `string` | いいえ | 空 |
| `acp-command` | `string` | いいえ | 空 |
| `knowledge-bases` | `knowledge-base-multi-selector` | いいえ | `[]` |
| `langbot-assets-enabled` | `boolean` | いいえ | true |
| `langbot-assets-mode` | `select` | いいえ | `auto` |
| `langbot-assets-gateway-host` | `string` | いいえ | `127.0.0.1` |
| `langbot-assets-gateway-port` | `integer` | いいえ | `0` |
| `langbot-assets-gateway-public-url` | `string` | いいえ | 空 |
| `langbot-assets-token-ttl` | `integer` | いいえ | `3600` |
| `timeout` | `integer` | いいえ | `300` |
| `reuse-session` | `boolean` | いいえ | true |
| `env-json` | `text` | いいえ | 空 |
| `ssh-connect-timeout` | `integer` | いいえ | `10` |
| `ssh-extra-options` | `string` | いいえ | 空 |
| `startup-timeout` | `integer` | いいえ | `30` |
| `initialize-timeout` | `integer` | いいえ | `120` |
| `create-session-if-missing` | `boolean` | いいえ | true |
| `streaming` | `boolean` | いいえ | true |
| `append-run-scope-prompt` | `boolean` | いいえ | true |
| `mcp-servers-json` | `text` | いいえ | 空 |

`append-run-scope-prompt` は LangBot アセットを有効にした場合に適用されます。MCP ブリッジがサーバーからの指示を返さない場合や、旧版やプレリリース版の OpenCode など、MCP 指示への対応を確認できない ACP Agent を利用する場合は、LangBot run ごとに最初のユーザーメッセージの先頭に簡潔なツール検索方法と Box の利用手順を追加します。Claude Code には、フォアグラウンドでツールを呼び出して結果を待ち、拒否された場合は呼び出しを中止して報告するよう短い指示も追加します。`false` に設定すると、すべてのモードで元のユーザーメッセージを送信します。

daemon の MCP ブリッジ、SDK Asset Gateway、およびサーバーからの指示に対応する SDK の一時 MCP ブリッジは、`initialize.instructions` にツールの検索方法と Box の利用手順を返します。OpenCode v1.17.10 以降の安定版はこのフィールドを読み取り、これらの接続で元のユーザーメッセージを受け取ります。daemon モードでこの動作を有効にするには、ACPAgentRunner プラグインとホスト上の daemon スクリプトの両方を更新してください。

`tools/list` でブリッジのツールを確認し、`langbot_list_assets` で利用が許可されたツールやナレッジベースを検索できます。一覧に `langbot_call_tool` がある場合は、それを使って通常のツールを呼び出せます。`langbot_get_tool_detail` も一覧にある場合は、先にそのツールで引数を確認してください。一覧に `langbot_retrieve_knowledge` がある場合は、ナレッジベースの検索に使用できます。

SDK Asset Gateway の `tools/list` は、`Authorization` ヘッダーに有効な run token がある場合、現在の run で許可されたツールだけを返します。run token がない場合は検索用の全カタログを返し、無効な token が指定された場合はリクエストを拒否します。

## Host 権限

- **`tools`**: `detail`, `call`
- **`knowledge_bases`**: `retrieve`
- **`history`**: `page`
- **`storage`**: `plugin`

## インストールと使用方法

1. LangBot プラグインマーケットからこのプラグインをインストールします。
2. Pipeline の Runner セレクターで下記 Runner ID を選択します。
3. 設定表に従って接続情報を入力し、機密値は管理画面の secret フィールドに保存します。

## セキュリティと制約

- Runner が利用できるのは、現在の実行で許可された LangBot リソースだけです。
- 外部サービスの可用性、モデル機能、レート制限は各プラットフォームに依存します。
- 高度な動作と製品固有の制約は、ルートの中国語 README または英語版 README_en_US.md を参照してください。


> Shared runtime / daemon upgrade: [required setup and safety contract](../README.md#shared-worker-candidate--daemon-upgrade). Shared 模式必须配置独立强 token 和端口；默认本地工作目录为 `/data/workspace`。请同时升级 daemon.py 与完整 pkg 目录；旧客户端不兼容。
