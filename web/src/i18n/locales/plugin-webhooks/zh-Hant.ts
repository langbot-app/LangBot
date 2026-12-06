export default {
  title: 'Webhook 位址',
  description:
    '外部系統可以向下方位址推送事件，插件收到後可以主動向使用者傳送訊息。位址無需登入即可存取，來源驗證由插件負責。',
  loadFailed: '載入 Webhook 位址失敗',
  prefixHint: '位址前綴來自設定項 api.webhook_prefix，請確保外部系統能夠存取。',
  copy: '複製位址',
  deliveries: '最近請求',
  noDeliveries: '還沒有收到請求。',
  stats24h: '近 24 小時：成功 {{ok}} · 失敗 {{failed}}',
  lastAt: '最近一次 {{time}}',
  refresh: '重新整理',
  loadMore: '載入更多',
  failedOnly: '只看失敗',
  sentCount: '傳送了 {{count}} 則訊息',
  openInMonitoring: '在監控中查看',
  deliveriesFailed: '載入請求記錄失敗',
};
