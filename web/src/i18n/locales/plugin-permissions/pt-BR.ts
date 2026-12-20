export default {
  managerRequired:
    'Gerenciar as permissões de plugins requer resource.manage. Somente contas podem confirmar concessões; chaves de API só podem revogar concessões existentes.',
  title: 'Permissões do plugin',
  compatibilityNote:
    'Este plugin não declara as permissões de que precisa. Por compatibilidade com versões anteriores, ele recebe as capacidades legadas de plugin abaixo, que você pode desativar uma a uma.',
  statusPending: 'Aguardando aprovação',
  statusNone: 'Nenhuma permissão necessária',
  grant: 'Conceder',
  pendingHint:
    'O plugin permanece desativado até que você conceda as permissões dele.',
  confirmTitle: 'Conceder permissões ao plugin',
  highlightedList: 'Atenção: {{items}}',
  listSeparator: ', ',
  grantCount: 'Conceder {{count}}',
  undeclared: 'Permissões não declaradas',
  pending: 'Confirmação de permissões necessária',
  saved: 'Permissões salvas',
  failed: 'Não foi possível atualizar as permissões',
  retry: 'Tentar novamente',
  revoke: 'Revogar',
  dangerous: 'Perigosa',
  sendsMessages: 'Envia mensagens do bot',
  sameAs: 'Equivale às operações do espaço de trabalho {{operations}}',
  requires: 'Requer {{permissions}}',
  review: 'Revisar',
  reviewLabel: 'Revisar permissões',
  confirmDescription:
    'Conceda as permissões selecionadas a esta instalação do plugin. Permissões perigosas e o envio de mensagens pelo bot são destacados.',
  grantInPlugin: 'Conceda primeiro esta operação nas permissões do plugin',
  workspaceOperations: 'Operações do espaço de trabalho',
  capabilities: 'Capacidades do plugin',
  granted: 'Concedida',
  grantedCount: '{{granted}} de {{total}} concedidas',
  empty: 'Este plugin não solicita nenhuma permissão.',
  pendingCount: 'Aguardando confirmação: {{count}}',
  searchPlaceholder: 'Pesquisar por nome ou ID…',
  selectAll: 'Selecionar tudo',
  noResults: 'Nenhuma permissão correspondente',
  willGrant: 'Conceder',
  willRevoke: 'Revogar',
  selectedCount: '{{count}} selecionadas',
  pendingChanges: '+{{added}} concedidas, −{{removed}} revogadas',
  newGrants: '{{count}} permissões serão concedidas',
  alsoRevoking: 'Também serão revogadas {{count}}.',
  capabilityGroup: {
    bot: 'Bots',
    models: 'Modelos',
    knowledge: 'Conhecimento',
    storage: 'Armazenamento',
    extensions: 'Plugins e MCP',
    runtime: 'Ambiente de execução',
    other: 'Outros',
  },
  capability: {
    langbot_info: {
      label: 'Versão do LangBot',
      description: 'Ler a versão do LangBot',
    },
    bot_read: {
      label: 'Ler bots',
      description: 'Listar bots e ler os detalhes deles',
    },
    agent_context_query: {
      label: 'Ler a consulta atual',
      description:
        'Lê a pergunta ou o resumo da tarefa, a identidade verificada da conversa e os IDs das bases autorizadas do plugin.',
    },
    agent_context: {
      label: 'Contexto do Agente',
      description:
        'Adicionar um contexto de sistema curto, por rodada, a um Agente. Não concede acesso a ferramentas.',
    },
    bot_message_send: {
      label: 'Enviar mensagens do bot',
      description: 'Enviar mensagens pelos bots do espaço de trabalho',
    },
    bot_platform_api: {
      label: 'API da plataforma',
      description:
        'Chamar APIs nativas da plataforma de mensagens por meio de um bot',
    },
    models_read: {
      label: 'Ler modelos',
      description: 'Listar os modelos configurados',
    },
    models_invoke: {
      label: 'Invocar modelos',
      description: 'Chamar modelos de LLM, embedding e rerank',
    },
    storage_plugin: {
      label: 'Armazenamento do plugin',
      description: 'Ler e gravar o armazenamento próprio deste plugin',
    },
    storage_workspace: {
      label: 'Armazenamento do espaço de trabalho',
      description:
        'Ler e gravar o armazenamento compartilhado em todo o espaço de trabalho',
    },
    knowledge_read: {
      label: 'Ler conhecimento',
      description: 'Listar e consultar bases de conhecimento',
    },
    knowledge_vector: {
      label: 'Armazenamento vetorial',
      description: 'Gravar, pesquisar e excluir vetores',
    },
    knowledge_parser: {
      label: 'Analisadores de documentos',
      description: 'Listar e invocar analisadores de documentos',
    },
    config_read: {
      label: 'Ler arquivos de configuração',
      description: 'Ler os arquivos de configuração enviados ao plugin',
    },
    plugin_tools: {
      label: 'Ferramentas de plugins',
      description: 'Listar e chamar ferramentas de outros plugins',
    },
    mcp: {
      label: 'MCP',
      description: 'Chamar ferramentas MCP e ler recursos MCP',
    },
    sandbox: {
      label: 'Sandbox',
      description: 'Obter um sandbox do Box e executar código nele',
    },
    schedule_plugin_tools: {
      label: 'Ferramentas de plugins para tarefas agendadas',
      description:
        'Permite que agentes agendados usem as ferramentas selecionadas explicitamente dos plugins indicados. Cada ferramenta é executada com as permissões do plugin que a fornece.',
    },
    schedule_sandbox: {
      label: 'Ferramentas de sandbox para tarefas agendadas',
      description:
        'Permite ao plugin agendar agentes para executar comandos ou manipular arquivos com ferramentas autorizadas em um sandbox isolado. O plugin não recebe acesso direto ao sandbox.',
    },
    plugin_read: {
      label: 'Ler plugins',
      description: 'Listar os plugins e comandos instalados',
    },
  },
};
