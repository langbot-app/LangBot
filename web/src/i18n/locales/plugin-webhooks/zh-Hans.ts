export default {
  title: 'Webhook 地址',
  description:
    '外部系统可以向下面的地址推送事件，插件收到后可以主动给用户发消息。地址无需登录即可访问，来源校验由插件负责。',
  loadFailed: '加载 Webhook 地址失败',
  prefixHint: '地址前缀来自配置项 api.webhook_prefix，请确保外部系统能够访问。',
  copy: '复制地址',
  deliveries: '最近请求',
  noDeliveries: '还没有收到请求。',
  stats24h: '近 24 小时：成功 {{ok}} · 失败 {{failed}}',
  lastAt: '最近一次 {{time}}',
  refresh: '刷新',
  loadMore: '加载更多',
  failedOnly: '只看失败',
  sentCount: '发送了 {{count}} 条消息',
  openInMonitoring: '在监控中查看',
  deliveriesFailed: '加载请求记录失败',
};
