export default {
  networkDiagnostics: {
    timeout:
      'O download expirou. Verifique sua rede ou proxy e tente novamente.',
    connection:
      'Não foi possível conectar à loja. Verifique sua rede ou proxy.',
    incomplete: 'O download foi interrompido. Tente novamente.',
    http: 'A loja recusou o download. Verifique o status e tente novamente mais tarde.',
    network:
      'Um erro de rede interrompeu a instalação. Verifique sua conexão e tente novamente.',
  },
  complete: 'Concluído',
  checkingPlugin: 'Verificar plugin',
  preparingPlugin: 'Preparar instalação',
  installDetails: 'Detalhes da instalação',
  stageProgress: 'Progresso da etapa',
  downloaded: '{{size}} baixados',
  processed: '{{completed}} / {{total}} Chats processados',
  installErrors: {
    plugin_permission_confirmation_required:
      'Não foi possível confirmar as permissões do plugin. Peça a um membro com as permissões necessárias para revisar o plugin e tente novamente.',
    plugin_version_unavailable:
      'A versão necessária do plugin não está disponível na loja. Tente novamente depois que ela for publicada ou migre apenas os dados.',
    plugin_download_timeout:
      'O download do plugin expirou. Verifique a rede e tente novamente.',
    plugin_marketplace_unavailable:
      'A loja não conseguiu fornecer o pacote do plugin. Tente novamente mais tarde.',
    plugin_download_failed:
      'Não foi possível baixar o plugin. Verifique a rede e tente novamente.',
    dependency_prepare_failed:
      'Não foi possível instalar as dependências do plugin. Verifique o ambiente de execução e tente novamente.',
    plugin_launch_failed:
      'Não foi possível iniciar o plugin. Verifique o ambiente de execução e tente novamente.',
  },
  autoDescription:
    'Os runners legados agora são plugins. Migre todos os Chats mantendo suas configurações. As configurações originais são salvas em backup; as conversas começam do zero.',
  viewPipelines: 'Ver Chats',
  autoInstall: 'Instalar plugins e migrar',
  dataOnly: 'Migrar apenas os dados',
  dataOnlyHint:
    'Para redes offline ou privadas. Instale você mesmo os plugins de runner correspondentes após a migração.',
  installing: 'Instalando os plugins necessários…',
  migrating: 'Migrando Chats…',
  summary: '{{migrated}} migrados; {{remaining}} precisam de atenção.',
  installFailed:
    'A instalação do plugin falhou. Expanda os detalhes para ver a etapa que falhou e tente novamente ou migre apenas os dados.',

  activationRetryHint:
    'Depois de verificar o ambiente de execução, atualize, selecione este Chat e confirme para tentar novamente apenas a ativação. A configuração salva dele não será migrada de novo.',
  details: 'Detalhes da migração',
  notices: {
    customRunner:
      'Runners personalizados legados precisam ser reescritos como runners de plugin antes de serem vinculados. Consulte a documentação de plugins: https://langbot.app/docs/en/plugin/dev/tutor',
    fieldDropped:
      'Campos ou seções legados não reconhecidos foram removidos da configuração ativa; os valores originais são mantidos no backup da migração.',
    valueRepaired:
      'Valores malformados ou ausentes foram corrigidos com os padrões da versão 4.10. Revise-os após a migração.',
    mixedRunner:
      'Havia uma seleção de runner nova e outra legada; a que pode ser usada foi mantida.',
    runnerConfigReplaced:
      'A configuração de runner no novo formato foi substituída pelo resultado da migração; a original é mantida no backup.',
    runnerAdded:
      'O plugin de runner necessário foi adicionado à lista de extensões deste Chat.',
    extensionPrefs:
      'Entradas inválidas nas configurações de extensões foram ignoradas.',
    runtimeUnavailable:
      'O ambiente de execução de plugins está desconectado. Restaure a conexão e tente novamente ou migre apenas os dados.',
    executionFailed:
      'A migração falhou. Verifique os logs do servidor e tente novamente.',
    pluginRequired:
      'Instale ou ative o plugin de runner mostrado acima e atualize a pré-visualização.',
    legacyArchive:
      'A configuração ativa terá apenas o runner selecionado. Todas as configurações originais de runners, inclusive as inativas, são mantidas no backup da migração.',
    contextDefaults:
      'O histórico usará os novos padrões de orçamento de contexto e de resumo em vez de um limite fixo de rodadas.',
    modelReasoning:
      'As configurações de raciocínio por modelo são preservadas e aplicadas pelo host.',
    serialTools:
      'As chamadas de ferramentas continuam sequenciais após a migração.',
    retrievalDefaults:
      'A recuperação usa os novos limites de top-k e de resultados. Revise-os após a migração.',
    boxReset:
      'As configurações de reutilização do sandbox são preservadas. O estado dos contêineres existentes não é migrado; novos sandboxes seguem as mesmas regras de reutilização.',
    persistentHistory:
      'Novas conversas usam histórico persistente e isolado. O histórico remoto existente não é importado.',
    tweaksDefault: 'Os tweaks do Langflow usam um objeto vazio por padrão.',
    timeoutDefault:
      'O Dify usa um tempo limite de requisição de 30 segundos por padrão.',
    historyReset:
      'O histórico de conversas e os identificadores de sessão existentes não são transferidos. Novas conversas começam após a migração.',
    sessionTitle: 'Novas sessões do WeKnora usam títulos gerados pelo plugin.',
    aliasRepaired:
      'O nome de campo antigo é mapeado para o substituto compatível.',
    nullDefault: 'Este valor vazio usa o novo padrão do plugin.',
    outputPolicy:
      'A configuração existente de visibilidade da saída de raciocínio é preservada.',
    filteredVariables:
      'Somente as variáveis compatíveis são transferidas; as variáveis reservadas são fornecidas pelo contexto da conversa.',
    identityPreserved:
      'A identidade de usuário do provedor mantém sua origem legada.',
    newDefaults:
      'As novas opções do plugin usam os padrões documentados; os valores compatíveis existentes são mantidos.',
    externalState:
      'Conclua ou cancele as interações remotas pendentes antes da migração; o estado em andamento delas não é transferido.',
    pluginVersion:
      'Instale a versão necessária do plugin e atualize. Versões anteriores não são compatíveis com esta migração.',
    schemaChanged:
      'A configuração do runner instalado não corresponde ao destino da migração. Verifique a versão do plugin e atualize.',
    runnerExcluded:
      'Este Chat exclui o plugin de runner necessário. Atualize primeiro as configurações de extensões dele.',
    boxTemplateInvalid:
      'Template de reutilização do sandbox inválido. Use {variable_name}; campos posicionais, conversões de formato e acesso a atributos não são suportados.',
    pendingInteraction:
      'Uma conversa está aguardando uma entrada. Conclua ou cancele-a antes da migração.',
  },
  title: 'Migração de Chats',
  description:
    'Selecione os Chats a migrar. As configurações originais são salvas em backup; as conversas começam do zero após a migração.',
  detected: '{{count}} Chats precisam de revisão da migração.',
  review: 'Revisar migração',
  readOnly: 'Somente gestores do espaço de trabalho podem migrar Chats.',
  previewError:
    'Pré-visualização indisponível. Atualize para verificar novamente.',
  submitting: 'Enviando os Chats selecionados…',
  running:
    'A migração está em andamento. Fechar esta caixa de diálogo não cancela a tarefa.',
  finished: 'Tarefa concluída. Confira abaixo o resultado de cada Chat.',
  failed: 'A tarefa falhou. Confira abaixo o resultado de cada Chat.',
  lost: 'O acompanhamento da tarefa foi perdido. O resultado é desconhecido; atualize a pré-visualização antes de qualquer outra ação.',
  requestError:
    'A requisição não foi concluída. Atualize a pré-visualização antes de selecionar novamente.',
  warningFallback: 'Revise esta configuração antes da migração.',
  blockerFallback:
    'Esta configuração ou condição do ambiente de execução não pode ser migrada com segurança. Resolva-a e atualize a pré-visualização.',
  changedFields: 'Campos alterados',
  activationHint:
    'A configuração foi salva, mas a ativação está pendente. Peça a um administrador do espaço de trabalho para verificar a disponibilidade do ambiente de execução e atualize. Não execute a migração novamente às cegas.',
  pluginHint:
    'Falta um plugin? Instale ou ative o runner dele em Extensões e atualize a pré-visualização.',
  extensions: 'Abrir Extensões',
  results: 'Resultados por Chat',
  selection: '{{count}} selecionados (máximo de 50)',
  confirm: 'Confirmo a migração dos Chats selecionados.',
  refresh: 'Atualizar pré-visualização',
  execute: 'Migrar Chats selecionados',
  legacyGate:
    'A configuração legada fica somente leitura até a migração. Salvar e depurar ficam indisponíveis para evitar conversões implícitas.',
  states: {
    ready: 'Pronto',
    needs_plugin: 'Plugin necessário',
    blocked: 'Bloqueado',
    already_current: 'Já atualizado',
    not_legacy: 'Não é legado',
    unsupported_runner: 'Runner não suportado',
    activation_pending: 'Ativação pendente',
    pending: 'Pendente',
    migrated: 'Migrado',
    stale: 'Pré-visualização desatualizada',
    failed: 'Falhou',
  },
};
