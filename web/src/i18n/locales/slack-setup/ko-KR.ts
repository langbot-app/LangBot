export default {
  permissionsHint:
    '메시지, 채널, 사용자, 파일, 반응 권한을 요청합니다. 메시지 수정·삭제, 반응, 멤버 변경, 채널 업데이트, App Home, 앱 수명 주기 이벤트를 구독하고 버튼/양식 콜백을 활성화합니다. 채널 답장에는 여전히 @멘션이 필요합니다. 기존 앱은 범위를 추가한 후 구독을 업데이트하고 다시 설치해야 합니다.',
  title: 'Slack 빠른 설정',
  description:
    'Slack 앱을 생성·설정하고 설치를 승인한 다음, 어댑터 자격 증명을 입력합니다.',
  saveFirst: '먼저 봇 초안을 만든 후 이 도우미를 여세요.',
  generate: 'App Configuration Tokens 생성',
  name: '앱 이름',
  redirect: 'OAuth 리디렉션 URL',
  webhook: 'Webhook URL',
  redirectHint:
    '이 URL은 브라우저에서만 접근할 수 있으면 됩니다. HTTPS 또는 http://localhost를 지원하며 공개 이벤트 Webhook은 필요하지 않습니다.',
  webhookHint: '공개 HTTPS URL을 사용하고 /bots/… 경로는 그대로 두세요.',
  create: '생성 및 설정',
  creating: '앱 생성 및 설정 중…',
  authorizing: '인증 완료 중…',
  waiting:
    '앱 설정이 완료되었습니다. Slack에서 설치를 승인한 후 이곳으로 돌아오세요.',
  authorize: 'Slack에서 승인',
  appTokenHint:
    'Socket Mode에는 App-Level Token도 필요합니다. Basic Information → App-Level Tokens에서 connections:write 권한의 Token을 생성하여 아래에 붙여 넣으세요.',
  openApp: '앱 설정 열기',
  failed: '설정 실패:',
  appCreated:
    '앱이 이미 생성되었습니다. 다시 시도하면 앱이 하나 더 생성됩니다. 기존 앱은 Slack에서 관리할 수 있습니다:',
  retry: '새로 설정 시작',
  success:
    '인증이 완료되었습니다. 아래 자격 증명을 적용한 후 봇 설정을 저장하세요.',
  apply: '어댑터 설정 채우기',
};
