export default {
  tab: '사용자 정의 메뉴',
  title: 'Official Account 사용자 정의 메뉴',
  description:
    'Official Account 채팅 하단의 버튼을 편집합니다. 계정을 LangBot에 연결하면 WeChat이 웹 콘솔에서 편집한 메뉴를 비활성화하므로, 여기에서 게시하세요.',
  status: {
    published: '게시됨',
    outOfSync: '동기화되지 않은 변경 사항',
    unpublished: 'WeChat에 동기화되지 않음',
    unknown: '게시 상태 알 수 없음',
  },
  actions: {
    import: 'WeChat에서 가져오기',
    importing: '가져오는 중…',
    save: '저장',
    saving: '저장 중…',
    more: '추가 작업',
    deleteRemote: 'WeChat의 메뉴 삭제',
    refresh: '동기화 상태 새로고침',
    addTop: '메뉴 추가',
    addSub: '하위 버튼 추가',
    saveAndSync: '저장 후 WeChat에 동기화',
    addTopFull: '최상위 메뉴 추가',
    deleteTop: '이 메뉴 삭제',
    deleteSub: '이 하위 버튼 삭제',
    moveUp: '위로 이동',
    moveDown: '아래로 이동',
  },
  unsaved: '저장하지 않은 변경 사항',
  botDisabled:
    '봇이 비활성화되어 있습니다. WeChat에서 메뉴를 가져오거나 동기화·삭제하려면 봇을 활성화하세요. 여기에서 편집과 저장은 계속할 수 있습니다.',
  validationSummary:
    '메뉴를 WeChat에 동기화하려면 버튼 {{count}}개를 더 수정해야 합니다.',
  structure: {
    title: '메뉴 구조',
    hint: '버튼을 클릭하여 편집하고, 화살표로 순서를 변경하세요.',
    needsFix: '확인 필요',
    subFull: '하위 버튼이 가득 찼습니다(최대 {{max}}개)',
    topFull: '최상위 메뉴가 가득 찼습니다(최대 {{max}}개)',
  },
  empty: {
    title: '아직 메뉴가 없습니다',
    description:
      'WeChat에 있던 메뉴를 가져오거나 처음부터 만드세요. 최상위 버튼은 최대 3개, 각 버튼의 하위 버튼은 최대 5개입니다.',
  },
  preview: {
    title: '미리보기',
    hint: '미리보기에서 버튼을 클릭하면 사용자에게 보이는 동작을 확인할 수 있습니다.',
    welcome: '안녕하세요, 무엇을 도와드릴까요?',
    clickedReply: '("{{name}}"을(를) 누르면 자동으로 답장합니다)',
    clickedAi: '("{{name}}"을(를) 누르면 사용자를 대신해 이 메시지를 보냅니다)',
    aiReply: 'AI가 채팅 설정에 따라 이 메시지에 답변합니다.',
    opensUrl: '웹페이지 열기: {{url}}',
    opensMiniprogram: '미니 프로그램 열기: {{appid}}',
    eventSent:
      '이벤트 {{key}}을(를) 전송하며, 이벤트 라우팅에 연결된 프로세서가 처리합니다.',
    empty: '(비어 있음)',
  },
  editor: {
    title: '버튼 설정',
    noSelection: '편집하려면 메뉴 구조나 미리보기에서 버튼을 선택하세요.',
    name: '버튼 이름',
    nameBytes: '{{used}}/{{max}}바이트(한자 1자는 약 3바이트)',
    type: '누를 때',
    topLevel: '최상위 메뉴',
    subLevel: '하위 버튼',
    defaultTopName: '메뉴 {{n}}',
    defaultSubName: '항목 {{n}}',
    subButtons: '하위 버튼({{count}}/{{max}})',
    groupHint:
      '최상위 메뉴를 누르면 하위 버튼이 열리며, 자체 동작은 실행되지 않습니다. 하위 버튼은 메뉴 구조에서 추가, 순서 변경, 삭제할 수 있습니다.',
  },
  types: {
    group: {
      label: '하위 버튼 열기',
      description: '여러 버튼을 하나의 메뉴로 묶습니다',
    },
    view: { label: '웹페이지 열기', description: '지정한 URL로 이동합니다' },
    miniprogram: {
      label: '미니 프로그램 열기',
      description: '연결된 미니 프로그램의 페이지를 엽니다',
    },
    reply: {
      label: '고정 텍스트로 답장',
      description: 'AI를 호출하지 않고 미리 설정한 텍스트로 답장합니다',
    },
    ai: {
      label: 'AI가 답장',
      description: '사용자를 대신해 메시지를 보내고 AI가 답변합니다',
    },
    event: {
      label: '이벤트 트리거(고급)',
      description: '이벤트 라우팅을 통해 에이전트 또는 플러그인이 처리합니다',
    },
    unsupported: {
      label: '지원되지 않는 유형',
      description:
        'WeChat 콘솔의 뉴스, 이미지 등 소재 버튼입니다. 다른 유형으로 변경하세요',
    },
  },
  fields: {
    url: 'URL',
    urlPlaceholder: 'https://example.com',
    appid: '미니 프로그램 AppID',
    appidPlaceholder: 'wx1234567890abcdef',
    pagepath: '미니 프로그램 페이지 경로',
    pagepathPlaceholder: 'pages/index/index',
    fallbackUrl: '대체 웹페이지',
    fallbackUrlHint:
      '미니 프로그램을 열 수 없는 구버전 WeChat 클라이언트에서는 이 URL을 대신 엽니다.',
    replyText: '답장 내용',
    replyTextPlaceholder: '예: 월요일부터 금요일 9:00-18:00에 영업합니다',
    replyTextHint:
      '사용자는 누르는 즉시 이 텍스트를 받으며, AI 크레딧은 사용되지 않습니다.',
    aiText: 'AI에게 보낼 메시지',
    aiTextPlaceholder: '예: 제품을 소개해 주세요',
    aiTextHint:
      'LangBot은 이를 사용자가 보낸 메시지로 처리하여 현재 채팅 파이프라인 또는 에이전트가 답변하게 합니다.',
    eventKey: '이벤트 키',
    eventKeyPlaceholder: 'ORDER_QUERY',
    eventKeyHint:
      '누르면 EventKey가 이 값인 platform.specific 이벤트(officialaccount.CLICK)가 발생합니다. 에이전트에 전달하려면 설정 → 이벤트 라우팅에서 바인딩을 추가하고 EventKey로 필터링하세요.',
    copyFilter: '필터 복사',
    filterCopied: '필터를 복사했습니다',
  },
  errors: {
    nameRequired: '버튼 이름을 입력하세요',
    nameTooLong: '이름이 너무 깁니다',
    urlInvalid: 'URL은 http:// 또는 https://로 시작해야 합니다',
    urlTooLong: 'URL은 1024바이트를 초과할 수 없습니다',
    appidRequired: '미니 프로그램 AppID를 입력하세요',
    pagepathRequired: '미니 프로그램 페이지 경로를 입력하세요',
    textRequired: '내용을 입력하세요',
    textTooLong: '내용은 2000자를 초과할 수 없습니다',
    keyRequired: '이벤트 키를 입력하세요',
    keyReserved: '이벤트 키는 lb:로 시작할 수 없습니다',
    keyTooLong: '이벤트 키는 128바이트를 초과할 수 없습니다',
    groupEmpty: '하위 버튼을 하나 이상 추가하세요',
    unsupported: '지원되는 버튼 유형으로 변경하세요',
  },
  importConfirm: {
    title: '현재 메뉴를 WeChat의 메뉴로 바꿀까요?',
    confirm: '가져오기',
    description:
      'Official Account의 현재 메뉴(웹 콘솔에서 편집했다가 WeChat이 비활성화한 메뉴 포함)를 읽어 LangBot에 저장하고 여기의 메뉴를 대체합니다. 저장 후 WeChat에 동기화를 클릭해야 WeChat에 반영됩니다.',
  },
  deleteConfirm: {
    title: 'WeChat의 메뉴를 삭제할까요?',
    description:
      'Official Account 채팅에 더 이상 메뉴가 표시되지 않습니다. LangBot에 저장된 메뉴는 보존되며 다시 게시할 수 있습니다.',
    confirm: '삭제',
  },
  toasts: {
    saved: '메뉴가 저장되었습니다',
    imported:
      '가져와서 LangBot에 저장했습니다. 확인한 후 저장 후 WeChat에 동기화를 클릭하세요.',
    importedEmpty: '현재 계정에 메뉴가 없습니다',
    importWarnings: '버튼 {{count}}개를 수정해야 합니다',
    deleted: 'WeChat의 메뉴가 삭제되었습니다',
    saveFailed: '메뉴를 저장하지 못했습니다',
    importFailed: '가져오기 실패',
    deleteFailed: '삭제 실패',
    savedBotDisabled:
      '저장되었습니다. 봇을 활성화한 후 다시 저장하면 WeChat에 동기화됩니다.',
    savedNotSynced: 'LangBot에 저장했지만 아직 WeChat에 동기화할 수 없습니다',
    synced: '저장하고 WeChat에 동기화했습니다',
    syncFailed: 'LangBot에 저장했지만 WeChat 동기화에 실패했습니다',
  },
  wechatErrors: {
    credentials:
      'AppID 또는 AppSecret이 올바르지 않습니다. 봇 설정을 확인하세요.',
    ipWhitelist:
      'LangBot 서버의 아웃바운드 IP가 계정의 IP 화이트리스트에 없습니다. 설정 탭의 "IP 화이트리스트"에 있는 주소를 복사하여 WeChat 개발자 플랫폼의 API IP 화이트리스트에 추가하세요.',
    unauthorized:
      '이 계정에는 사용자 정의 메뉴 API 권한이 없습니다. 미인증 구독 계정은 일반적으로 권한이 없으며, 서비스 계정과 인증된 구독 계정은 사용할 수 있습니다.',
    url: '잘못된 URL이 있습니다. 버튼의 URL을 확인하세요.',
    buttonCount: '버튼 수가 WeChat 제한을 초과했습니다.',
    buttonName: '버튼 이름이 너무 깁니다.',
    buttonKey: '이벤트 키가 WeChat 제한에 맞지 않습니다.',
    miniprogram:
      '미니 프로그램이 이 계정에 연결되어 있지 않습니다. 먼저 WeChat 콘솔에서 연결하세요.',
    noMenu: '이 계정에는 API로 게시한 메뉴가 없습니다.',
    generic: 'WeChat 오류 {{errcode}}: {{errmsg}}',
  },
};
