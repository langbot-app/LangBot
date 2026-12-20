export default {
  tab: 'Menu personalizado',
  title: 'Menu personalizado da Conta Oficial',
  description:
    'Edite os botões na parte inferior do chat da Conta Oficial. Depois que a conta é conectada ao LangBot, o WeChat desativa os menus editados no console web dele, então publique-os por aqui.',
  status: {
    published: 'Publicado',
    outOfSync: 'Alterações não sincronizadas',
    unpublished: 'Não sincronizado com o WeChat',
    unknown: 'Status de publicação desconhecido',
  },
  actions: {
    import: 'Importar do WeChat',
    importing: 'Importando…',
    save: 'Salvar',
    saving: 'Salvando…',
    more: 'Mais ações',
    deleteRemote: 'Excluir o menu no WeChat',
    refresh: 'Atualizar status de sincronização',
    addTop: 'Adicionar menu',
    addSub: 'Adicionar sub-botão',
    saveAndSync: 'Salvar e sincronizar com o WeChat',
    addTopFull: 'Adicionar menu de nível superior',
    deleteTop: 'Excluir este menu',
    deleteSub: 'Excluir este sub-botão',
    moveUp: 'Mover para cima',
    moveDown: 'Mover para baixo',
  },
  unsaved: 'Alterações não salvas',
  botDisabled:
    'O bot está desativado. Ative-o para importar, sincronizar ou excluir o menu no WeChat; você ainda pode editar e salvar aqui.',
  validationSummary:
    '{{count}} botão(ões) ainda precisa(m) de atenção antes que o menu possa ser sincronizado com o WeChat.',
  structure: {
    title: 'Estrutura do menu',
    hint: 'Clique em um botão para editá-lo; use as setas para reordenar.',
    needsFix: 'Precisa de atenção',
    subFull: 'Sub-botões completos (máx. {{max}})',
    topFull: 'Menus de nível superior completos (máx. {{max}})',
  },
  empty: {
    title: 'Nenhum menu ainda',
    description:
      'Importe o menu que você já tinha no WeChat ou comece do zero. Até 3 botões de nível superior, cada um com até 5 sub-botões.',
  },
  preview: {
    title: 'Pré-visualização',
    hint: 'Clique em um botão na pré-visualização para ver o que os usuários recebem.',
    welcome: 'Olá, como posso ajudar?',
    clickedReply: '(Tocar em "{{name}}" responde automaticamente)',
    clickedAi: '(Tocar em "{{name}}" envia esta mensagem em nome do usuário)',
    aiReply: 'A IA responde a esta mensagem usando a configuração do seu Chat.',
    opensUrl: 'Abre a página web: {{url}}',
    opensMiniprogram: 'Abre o miniprograma: {{appid}}',
    eventSent:
      'Envia o evento {{key}}, tratado pelo processador vinculado no roteamento de eventos.',
    empty: '(vazio)',
  },
  editor: {
    title: 'Configurações do botão',
    noSelection:
      'Selecione um botão em Estrutura do menu ou na pré-visualização para editá-lo.',
    name: 'Nome do botão',
    nameBytes:
      '{{used}}/{{max}} bytes (um caractere chinês ocupa cerca de 3 bytes)',
    type: 'Ao tocar',
    topLevel: 'Menu de nível superior',
    subLevel: 'Sub-botão',
    defaultTopName: 'Menu {{n}}',
    defaultSubName: 'Item {{n}}',
    subButtons: 'Sub-botões ({{count}}/{{max}})',
    groupHint:
      'Tocar em um menu de nível superior abre os sub-botões dele e não aciona nada por si só. Adicione, reordene e exclua sub-botões em Estrutura do menu.',
  },
  types: {
    group: {
      label: 'Abrir sub-botões',
      description: 'Agrupar vários botões em um menu',
    },
    view: { label: 'Abrir página web', description: 'Ir para uma URL' },
    miniprogram: {
      label: 'Abrir miniprograma',
      description: 'Abrir uma página de um miniprograma vinculado',
    },
    reply: {
      label: 'Responder com texto fixo',
      description: 'Responder com um texto predefinido, sem chamar a IA',
    },
    ai: {
      label: 'Deixar a IA responder',
      description: 'Envia uma mensagem em nome do usuário e a IA responde',
    },
    event: {
      label: 'Acionar evento (avançado)',
      description:
        'Tratado por um Agente ou plugin por meio do roteamento de eventos',
    },
    unsupported: {
      label: 'Tipo não suportado',
      description:
        'Botões de notícias, imagens e outros materiais do console do WeChat; mude para outro tipo',
    },
  },
  fields: {
    url: 'URL',
    urlPlaceholder: 'https://example.com',
    appid: 'AppID do miniprograma',
    appidPlaceholder: 'wx1234567890abcdef',
    pagepath: 'Caminho da página do miniprograma',
    pagepathPlaceholder: 'pages/index/index',
    fallbackUrl: 'Página web alternativa',
    fallbackUrlHint:
      'Clientes antigos do WeChat que não conseguem abrir miniprogramas abrem esta URL no lugar.',
    replyText: 'Texto da resposta',
    replyTextPlaceholder:
      'ex.: Funcionamos de segunda a sexta, das 9:00 às 18:00',
    replyTextHint:
      'Os usuários recebem este texto logo após tocar, sem consumir créditos de IA.',
    aiText: 'Mensagem enviada à IA',
    aiTextPlaceholder: 'ex.: Fale sobre seus produtos',
    aiTextHint:
      'O LangBot trata isto como uma mensagem do usuário e deixa o Pipeline de Chat ou o Agente atual responder.',
    eventKey: 'Chave do evento',
    eventKeyPlaceholder: 'ORDER_QUERY',
    eventKeyHint:
      'Tocar emite um evento platform.specific (officialaccount.CLICK) cujo EventKey é este valor. Adicione um vínculo em Configuração → Roteamento de eventos e filtre por EventKey para encaminhá-lo a um Agente.',
    copyFilter: 'Copiar filtro',
    filterCopied: 'Filtro copiado',
  },
  errors: {
    nameRequired: 'Digite um nome para o botão',
    nameTooLong: 'O nome é longo demais',
    urlInvalid: 'A URL deve começar com http:// ou https://',
    urlTooLong: 'A URL não pode exceder 1024 bytes',
    appidRequired: 'Digite o AppID do miniprograma',
    pagepathRequired: 'Digite o caminho da página do miniprograma',
    textRequired: 'Digite o texto',
    textTooLong: 'O texto não pode exceder 2000 caracteres',
    keyRequired: 'Digite uma chave de evento',
    keyReserved: 'A chave do evento não pode começar com lb:',
    keyTooLong: 'A chave do evento não pode exceder 128 bytes',
    groupEmpty: 'Adicione pelo menos um sub-botão',
    unsupported: 'Mude para um tipo de botão suportado',
  },
  importConfirm: {
    title: 'Substituir o menu atual pelo do WeChat?',
    confirm: 'Importar',
    description:
      'Lê o menu atual da Conta Oficial (inclusive um editado no console web e desativado pelo WeChat) e o salva no LangBot, substituindo o menu daqui. Ele só chega ao WeChat depois que você clicar em Salvar e sincronizar com o WeChat.',
  },
  deleteConfirm: {
    title: 'Excluir o menu no WeChat?',
    description:
      'O chat da Conta Oficial deixará de exibir um menu. O menu salvo no LangBot é mantido e pode ser publicado novamente.',
    confirm: 'Excluir',
  },
  toasts: {
    saved: 'Menu salvo',
    imported:
      'Importado e salvo no LangBot. Revise-o e clique em Salvar e sincronizar com o WeChat.',
    importedEmpty: 'A conta não tem nenhum menu no momento',
    importWarnings: '{{count}} botão(ões) precisa(m) de alterações',
    deleted: 'O menu no WeChat foi excluído',
    saveFailed: 'Falha ao salvar o menu',
    importFailed: 'Falha na importação',
    deleteFailed: 'Falha ao excluir',
    savedBotDisabled:
      'Salvo. Ative o bot e salve novamente para sincronizá-lo com o WeChat.',
    savedNotSynced:
      'Salvo no LangBot, mas ainda não pode ser sincronizado com o WeChat',
    synced: 'Salvo e sincronizado com o WeChat',
    syncFailed: 'Salvo no LangBot, mas a sincronização com o WeChat falhou',
  },
  wechatErrors: {
    credentials:
      'O AppID ou o AppSecret está incorreto. Verifique a configuração do bot.',
    ipWhitelist:
      'O IP de saída do servidor do LangBot não está na lista de IPs permitidos da conta. Copie os endereços em "IP Whitelist" na aba Configuração e adicione-os à lista de IPs permitidos da API na plataforma de desenvolvedores do WeChat.',
    unauthorized:
      'Esta conta não tem permissão para a API de menu personalizado. Contas de assinatura não verificadas geralmente não têm; contas de serviço e contas de assinatura verificadas têm.',
    url: 'Uma URL é inválida. Verifique as URLs dos seus botões.',
    buttonCount: 'O número de botões excede os limites do WeChat.',
    buttonName: 'O nome de um botão é longo demais.',
    buttonKey: 'Uma chave de evento não atende aos limites do WeChat.',
    miniprogram:
      'O miniprograma não está vinculado a esta conta. Vincule-o primeiro no console do WeChat.',
    noMenu: 'A conta não tem nenhum menu publicado pela API.',
    generic: 'O WeChat retornou o erro {{errcode}}: {{errmsg}}',
  },
};
