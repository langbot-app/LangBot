export default {
  networkDiagnostics: {
    timeout:
      '다운로드 시간이 초과되었습니다. 네트워크나 프록시를 확인하고 다시 시도하세요.',
    connection:
      '마켓플레이스에 연결할 수 없습니다. 네트워크나 프록시를 확인하세요.',
    incomplete: '다운로드가 중단되었습니다. 다시 시도하세요.',
    http: '마켓플레이스가 다운로드를 거부했습니다. 상태를 확인하고 나중에 다시 시도하세요.',
    network:
      '네트워크 오류로 설치가 중단되었습니다. 연결을 확인하고 다시 시도하세요.',
  },
  complete: '완료',
  checkingPlugin: '플러그인 확인',
  preparingPlugin: '설치 준비',
  installDetails: '설치 상세 정보',
  stageProgress: '단계 진행률',
  downloaded: '{{size}} 다운로드됨',
  processed: '채팅 {{completed}} / {{total}}개 처리됨',
  installErrors: {
    plugin_permission_confirmation_required:
      '플러그인 권한을 확인할 수 없습니다. 필요한 권한이 있는 멤버에게 플러그인 검토를 요청한 후 다시 시도하세요.',
    plugin_version_unavailable:
      '필요한 플러그인 버전이 마켓플레이스에 없습니다. 게시된 후 다시 시도하거나 데이터만 마이그레이션하세요.',
    plugin_download_timeout:
      '플러그인 다운로드 시간이 초과되었습니다. 네트워크를 확인하고 다시 시도하세요.',
    plugin_marketplace_unavailable:
      '마켓플레이스에서 플러그인 패키지를 제공할 수 없습니다. 나중에 다시 시도하세요.',
    plugin_download_failed:
      '플러그인을 다운로드할 수 없습니다. 네트워크를 확인하고 다시 시도하세요.',
    dependency_prepare_failed:
      '플러그인 의존성을 설치할 수 없습니다. 런타임 환경을 확인하고 다시 시도하세요.',
    plugin_launch_failed:
      '플러그인을 시작할 수 없습니다. 런타임 환경을 확인하고 다시 시도하세요.',
  },
  autoDescription:
    '기존 Runner는 이제 플러그인입니다. 설정을 유지한 채 모든 채팅을 마이그레이션합니다. 원본 설정은 백업되며 대화는 새로 시작됩니다.',
  viewPipelines: '채팅 보기',
  autoInstall: '플러그인 설치 후 마이그레이션',
  dataOnly: '데이터만 마이그레이션',
  dataOnlyHint:
    '오프라인 또는 사설 네트워크용입니다. 마이그레이션 후 해당 Runner 플러그인을 직접 설치하세요.',
  installing: '필요한 플러그인 설치 중…',
  migrating: '채팅 마이그레이션 중…',
  summary:
    '{{migrated}}개 마이그레이션 완료, {{remaining}}개는 확인이 필요합니다.',
  installFailed:
    '플러그인 설치에 실패했습니다. 상세 정보를 펼쳐 실패한 단계를 확인한 후 다시 시도하거나 데이터만 마이그레이션하세요.',

  activationRetryHint:
    '런타임을 확인한 후 새로고침하고 이 채팅을 선택해 확인하면 활성화만 다시 시도합니다. 저장된 설정은 다시 마이그레이션하지 않습니다.',
  details: '마이그레이션 상세 정보',
  notices: {
    customRunner:
      '기존 커스텀 Runner는 플러그인 Runner로 다시 작성해야 연결할 수 있습니다. 플러그인 문서를 참고하세요: https://langbot.app/docs/en/plugin/dev/tutor',
    fieldDropped:
      '인식할 수 없는 기존 필드나 섹션을 활성 설정에서 제거했습니다. 원래 값은 마이그레이션 백업에 보관됩니다.',
    valueRepaired:
      '형식이 잘못되었거나 누락된 값을 4.10 기본값으로 복구했습니다. 마이그레이션 후 확인하세요.',
    mixedRunner:
      '새 Runner 선택과 기존 Runner 선택이 모두 있어 사용 가능한 쪽을 유지했습니다.',
    runnerConfigReplaced:
      '기존의 새 형식 Runner 설정은 마이그레이션 결과로 대체됩니다. 원본은 백업에 보관됩니다.',
    runnerAdded: '필요한 Runner 플러그인을 이 채팅의 확장 목록에 추가했습니다.',
    extensionPrefs: '확장 설정의 잘못된 항목은 무시했습니다.',
    runtimeUnavailable:
      '플러그인 런타임의 연결이 끊어졌습니다. 연결을 복구하고 다시 시도하거나 데이터만 마이그레이션하세요.',
    executionFailed:
      '마이그레이션에 실패했습니다. 서버 로그를 확인하고 다시 시도하세요.',
    pluginRequired:
      '위에 표시된 Runner 플러그인을 설치하거나 활성화한 다음 미리보기를 새로고침하세요.',
    legacyArchive:
      '활성 설정에는 선택한 Runner만 남습니다. 비활성 설정을 포함한 모든 기존 Runner 설정은 마이그레이션 백업에 보관됩니다.',
    contextDefaults:
      '기록에는 고정된 턴 수 제한 대신 새 컨텍스트 예산과 요약 기본값이 적용됩니다.',
    modelReasoning: '모델별 추론 설정은 유지되며 호스트가 적용합니다.',
    serialTools: '마이그레이션 후에도 도구 호출은 순차적으로 실행됩니다.',
    retrievalDefaults:
      '검색에는 새 top-k 및 결과 제한이 적용됩니다. 마이그레이션 후 확인하세요.',
    boxReset:
      '샌드박스 재사용 설정은 유지됩니다. 기존 컨테이너 상태는 마이그레이션되지 않으며, 새 샌드박스는 같은 재사용 규칙을 따릅니다.',
    persistentHistory:
      '새 대화에는 영구적으로 격리된 기록을 사용합니다. 기존 원격 기록은 가져오지 않습니다.',
    tweaksDefault: 'Langflow tweaks의 기본값은 빈 객체입니다.',
    timeoutDefault: 'Dify는 기본적으로 30초의 요청 제한 시간을 사용합니다.',
    historyReset:
      '기존 대화 기록과 세션 식별자는 이전되지 않습니다. 마이그레이션 후에는 새 대화가 시작됩니다.',
    sessionTitle: '새 WeKnora 세션은 플러그인이 생성한 제목을 사용합니다.',
    aliasRepaired: '이전 필드 이름은 지원되는 새 이름으로 매핑됩니다.',
    nullDefault: '이 빈 값에는 새 플러그인 기본값이 사용됩니다.',
    outputPolicy: '기존 추론 출력 표시 설정은 유지됩니다.',
    filteredVariables:
      '지원되는 변수만 이전됩니다. 예약 변수는 대화 컨텍스트에서 제공됩니다.',
    identityPreserved: '공급자 사용자 식별 정보는 기존 출처를 유지합니다.',
    newDefaults:
      '새 플러그인 옵션은 문서에 명시된 기본값을 사용하며, 지원되는 기존 값은 유지됩니다.',
    externalState:
      '마이그레이션 전에 대기 중인 원격 상호작용을 완료하거나 취소하세요. 진행 중인 상태는 이전되지 않습니다.',
    pluginVersion:
      '필요한 플러그인 버전을 설치한 후 새로고침하세요. 이전 버전은 이 마이그레이션과 호환되지 않습니다.',
    schemaChanged:
      '설치된 Runner 설정이 마이그레이션 대상과 일치하지 않습니다. 플러그인 버전을 확인하고 새로고침하세요.',
    runnerExcluded:
      '이 채팅에서 필요한 Runner 플러그인이 제외되어 있습니다. 먼저 확장 설정을 수정하세요.',
    boxTemplateInvalid:
      '잘못된 샌드박스 재사용 템플릿입니다. {variable_name} 형식을 사용하세요. 위치 필드, 형식 변환, 속성 접근은 지원되지 않습니다.',
    pendingInteraction:
      '입력을 기다리는 대화가 있습니다. 마이그레이션 전에 완료하거나 취소하세요.',
  },
  title: '채팅 마이그레이션',
  description:
    '마이그레이션할 채팅을 선택하세요. 원본 설정은 백업되며, 마이그레이션 후 대화는 새로 시작됩니다.',
  detected: '채팅 {{count}}개의 마이그레이션 검토가 필요합니다.',
  review: '마이그레이션 검토',
  readOnly: '워크스페이스 관리자만 채팅을 마이그레이션할 수 있습니다.',
  previewError: '미리보기를 사용할 수 없습니다. 새로고침해 다시 확인하세요.',
  submitting: '선택한 채팅 제출 중…',
  running:
    '마이그레이션을 진행 중입니다. 이 창을 닫아도 작업은 취소되지 않습니다.',
  finished: '작업이 완료되었습니다. 아래에서 채팅별 결과를 확인하세요.',
  failed: '작업이 실패했습니다. 아래에서 채팅별 결과를 확인하세요.',
  lost: '작업 상태를 더 이상 확인할 수 없어 결과를 알 수 없습니다. 다른 작업을 하기 전에 미리보기를 새로고침하세요.',
  requestError:
    '요청이 완료되지 않았습니다. 미리보기를 새로고침한 후 다시 선택하세요.',
  warningFallback: '마이그레이션 전에 이 설정을 확인하세요.',
  blockerFallback:
    '이 설정 또는 실행 상태는 안전하게 마이그레이션할 수 없습니다. 문제를 해결하고 미리보기를 새로고침하세요.',
  changedFields: '변경된 필드',
  activationHint:
    '설정은 저장되었지만 활성화 대기 중입니다. 워크스페이스 관리자에게 런타임 상태 확인을 요청한 후 새로고침하세요. 확인 없이 마이그레이션을 다시 실행하지 마세요.',
  pluginHint:
    '플러그인이 없나요? 확장에서 해당 Runner를 설치하거나 활성화한 후 미리보기를 새로고침하세요.',
  extensions: '확장 열기',
  results: '채팅별 결과',
  selection: '{{count}}개 선택됨(최대 50개)',
  confirm: '선택한 채팅의 마이그레이션에 동의합니다.',
  refresh: '미리보기 새로고침',
  execute: '선택한 채팅 마이그레이션',
  legacyGate:
    '기존 설정은 마이그레이션 전까지 읽기 전용입니다. 암묵적인 변환을 막기 위해 저장과 디버그를 사용할 수 없습니다.',
  states: {
    ready: '준비됨',
    needs_plugin: '플러그인 필요',
    blocked: '차단됨',
    already_current: '이미 최신 버전',
    not_legacy: '기존 버전 아님',
    unsupported_runner: '지원되지 않는 Runner',
    activation_pending: '활성화 대기 중',
    pending: '대기 중',
    migrated: '마이그레이션 완료',
    stale: '만료된 미리보기',
    failed: '실패',
  },
};
