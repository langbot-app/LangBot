export default {
  title: 'Webhook URL',
  description:
    '외부 시스템이 이 URL로 이벤트를 보내면 플러그인이 사용자에게 먼저 메시지를 보낼 수 있습니다. URL은 공개되며, 호출자 검증은 플러그인이 담당합니다.',
  loadFailed: 'Webhook URL을 불러오지 못했습니다',
  prefixHint:
    'URL 접두사는 api.webhook_prefix 설정값을 사용합니다. 외부 시스템에서 접근할 수 있는지 확인하세요.',
  copy: 'URL 복사',
  deliveries: '최근 요청',
  noDeliveries: '아직 받은 요청이 없습니다.',
  stats24h: '최근 24시간: 성공 {{ok}} · 실패 {{failed}}',
  lastAt: '마지막 요청 {{time}}',
  refresh: '새로 고침',
  loadMore: '더 보기',
  failedOnly: '실패만 보기',
  sentCount: '메시지 {{count}}개 전송',
  openInMonitoring: '모니터링에서 보기',
  deliveriesFailed: '요청 기록을 불러오지 못했습니다',
};
