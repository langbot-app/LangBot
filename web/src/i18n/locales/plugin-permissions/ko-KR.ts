export default {
  managerRequired:
    '플러그인 권한을 관리하려면 resource.manage가 필요합니다. 권한 승인은 계정만 할 수 있으며, API 키는 기존 승인을 취소하는 것만 가능합니다.',
  title: '플러그인 권한',
  compatibilityNote:
    '이 플러그인은 필요한 권한을 선언하지 않았습니다. 하위 호환을 위해 아래의 기존 플러그인 기능이 부여되며, 하나씩 끌 수 있습니다.',
  statusPending: '승인 필요',
  statusNone: '필요한 권한 없음',
  grant: '승인',
  pendingHint: '권한을 승인할 때까지 플러그인은 비활성화 상태로 유지됩니다.',
  confirmTitle: '플러그인 권한 승인',
  highlightedList: '주의: {{items}}',
  listSeparator: ', ',
  grantCount: '{{count}}개 승인',
  undeclared: '선언되지 않은 권한',
  pending: '권한 확인 필요',
  saved: '권한이 저장되었습니다',
  failed: '권한을 업데이트할 수 없습니다',
  retry: '다시 시도',
  revoke: '철회',
  dangerous: '위험',
  sendsMessages: '봇 메시지를 전송함',
  sameAs: '워크스페이스 작업 {{operations}}과(와) 동일',
  requires: '{{permissions}} 필요',
  review: '검토',
  reviewLabel: '권한 검토',
  confirmDescription:
    '선택한 권한을 이 플러그인 설치에 부여합니다. 위험 권한과 봇 메시지 전송은 강조 표시됩니다.',
  grantInPlugin: '먼저 플러그인 권한에서 이 작업을 승인하세요',
  workspaceOperations: '워크스페이스 작업',
  capabilities: '플러그인 기능',
  granted: '승인됨',
  grantedCount: '{{total}}개 중 {{granted}}개 승인됨',
  empty: '이 플러그인은 권한을 요청하지 않습니다.',
  pendingCount: '확인 대기 중: {{count}}개',
  searchPlaceholder: '이름 또는 ID로 검색…',
  selectAll: '모두 선택',
  noResults: '일치하는 권한 없음',
  willGrant: '승인',
  willRevoke: '철회',
  selectedCount: '{{count}}개 선택됨',
  pendingChanges: '+{{added}}개 승인, −{{removed}}개 취소',
  newGrants: '{{count}}개의 권한이 승인됩니다',
  alsoRevoking: '{{count}}개는 함께 취소됩니다.',
  capabilityGroup: {
    bot: '봇',
    models: '모델',
    knowledge: '지식',
    storage: '저장 공간',
    extensions: '플러그인 및 MCP',
    runtime: '런타임',
    other: '기타',
  },
  capability: {
    langbot_info: {
      label: 'LangBot 버전',
      description: 'LangBot 버전을 읽습니다',
    },
    bot_read: {
      label: '봇 읽기',
      description: '봇 목록을 조회하고 봇 상세 정보를 읽습니다',
    },
    agent_context_query: {
      label: '현재 검색 질의 읽기',
      description:
        '이번 턴의 질문 또는 작업 요약, 확인된 채팅 신원, 플러그인에 허용된 지식 베이스 ID를 읽습니다.',
    },
    agent_context: {
      label: '에이전트 컨텍스트',
      description:
        '에이전트에 턴별 짧은 시스템 컨텍스트를 추가합니다. 도구 접근 권한은 부여하지 않습니다.',
    },
    bot_message_send: {
      label: '봇 메시지 전송',
      description: '워크스페이스 봇을 통해 메시지를 보냅니다',
    },
    bot_platform_api: {
      label: '플랫폼 API',
      description: '봇을 통해 IM 플랫폼의 원본 API를 호출합니다',
    },
    models_read: {
      label: '모델 읽기',
      description: '설정된 모델 목록을 조회합니다',
    },
    models_invoke: {
      label: '모델 호출',
      description: 'LLM, 임베딩, 리랭크 모델을 호출합니다',
    },
    storage_plugin: {
      label: '플러그인 저장소',
      description: '이 플러그인 전용 저장소를 읽고 씁니다',
    },
    storage_workspace: {
      label: '워크스페이스 저장소',
      description: '워크스페이스 전체에서 공유하는 저장소를 읽고 씁니다',
    },
    knowledge_read: {
      label: '지식 읽기',
      description: '지식 베이스 목록을 조회하고 검색합니다',
    },
    knowledge_vector: {
      label: '벡터 저장소',
      description: '벡터를 쓰고, 검색하고, 삭제합니다',
    },
    knowledge_parser: {
      label: '문서 파서',
      description: '문서 파서 목록을 조회하고 호출합니다',
    },
    config_read: {
      label: '설정 파일 읽기',
      description: '업로드된 플러그인 설정 파일을 읽습니다',
    },
    plugin_tools: {
      label: '플러그인 도구',
      description: '다른 플러그인의 도구 목록을 조회하고 호출합니다',
    },
    mcp: {
      label: 'MCP',
      description: 'MCP 도구를 호출하고 MCP 리소스를 읽습니다',
    },
    sandbox: {
      label: '샌드박스',
      description: 'Box 샌드박스를 확보하고 코드를 실행합니다',
    },
    schedule_plugin_tools: {
      label: '예약 작업용 플러그인 도구',
      description:
        '예약된 에이전트가 지정한 플러그인에서 명시적으로 선택한 도구를 사용할 수 있게 합니다. 각 도구는 해당 플러그인에 부여된 권한으로 실행됩니다.',
    },
    schedule_sandbox: {
      label: '예약 작업용 샌드박스 도구',
      description:
        '플러그인이 에이전트를 예약하여, 격리된 샌드박스에서 승인된 도구로 명령을 실행하거나 파일을 다룰 수 있게 합니다. 플러그인에 샌드박스 직접 접근 권한을 주지는 않습니다.',
    },
    plugin_read: {
      label: '플러그인 읽기',
      description: '설치된 플러그인과 명령 목록을 조회합니다',
    },
  },
};
