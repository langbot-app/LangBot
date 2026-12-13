export default {
  permissionsHint:
    'Solicita permissões de mensagens, canais, usuários, arquivos e reações. Assina eventos de edição/exclusão, reações, participação, atualizações de canais, App Home e ciclo de vida do app; ativa callbacks de botões/formulários. As respostas em canais ainda exigem uma @menção. Apps existentes precisam atualizar as assinaturas e ser reinstalados após a adição de escopos.',
  title: 'Configuração rápida do Slack',
  description:
    'Crie e configure um app do Slack, autorize a instalação e preencha as credenciais do adaptador.',
  saveFirst: 'Crie primeiro o rascunho do bot e depois abra este assistente.',
  generate: 'Gerar App Configuration Tokens',
  name: 'Nome do app',
  redirect: 'URL de retorno do OAuth',
  webhook: 'URL do Webhook',
  redirectHint:
    'Somente o seu navegador precisa acessar esta URL. HTTPS ou http://localhost são suportados; não é necessário um Webhook público de eventos.',
  webhookHint:
    'Use sua URL HTTPS pública e mantenha o caminho /bots/… inalterado.',
  create: 'Criar e configurar',
  creating: 'Criando e configurando o app…',
  authorizing: 'Concluindo a autorização…',
  waiting:
    'O app está configurado. Autorize a instalação dele no Slack e depois volte aqui.',
  authorize: 'Autorizar no Slack',
  appTokenHint:
    'O Socket Mode também precisa de um App-Level Token. Em Basic Information → App-Level Tokens, gere um Token com connections:write e cole-o abaixo.',
  openApp: 'Abrir configurações do app',
  failed: 'A configuração falhou:',
  appCreated:
    'Um app já foi criado. Tentar novamente criará outro app; você pode gerenciar o existente no Slack:',
  retry: 'Iniciar nova configuração',
  success:
    'Autorização concluída. Aplique as credenciais abaixo e salve a configuração do bot.',
  apply: 'Preencher configuração do adaptador',
};
