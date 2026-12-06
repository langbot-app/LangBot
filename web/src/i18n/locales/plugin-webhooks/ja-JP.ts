export default {
  title: 'Webhook URL',
  description:
    '外部システムは以下の URL にイベントを送信でき、プラグインはそれを受けてユーザーへ能動的にメッセージを送れます。URL は認証不要で公開されるため、送信元の検証はプラグインが行います。',
  loadFailed: 'Webhook URL の読み込みに失敗しました',
  prefixHint:
    'URL のプレフィックスは api.webhook_prefix の設定値です。外部システムからアクセスできることを確認してください。',
  copy: 'URL をコピー',
  deliveries: '最近のリクエスト',
  noDeliveries: 'まだリクエストを受信していません。',
  stats24h: '直近 24 時間：成功 {{ok}} · 失敗 {{failed}}',
  lastAt: '最終受信 {{time}}',
  refresh: '更新',
  loadMore: 'さらに読み込む',
  failedOnly: '失敗のみ',
  sentCount: '{{count}} 件のメッセージを送信',
  openInMonitoring: 'モニタリングで表示',
  deliveriesFailed: 'リクエストの読み込みに失敗しました',
};
