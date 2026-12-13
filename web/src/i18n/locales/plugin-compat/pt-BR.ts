export default {
  rangeAtLeast: '≥ {{min}}',
  rangeAtMost: '≤ {{max}}',
  rangeSeparator: ', ',
  rangeAny: 'qualquer versão',
  declared: 'Compatível com LangBot {{range}}',
  badge: 'Incompatível',
  badgeInvalid: 'Intervalo inválido',
  incompatibleTitle: 'Este plugin não é compatível com sua versão do LangBot',
  incompatibleBody:
    'O plugin declara LangBot {{range}}; você está usando a {{current}}. Ele pode não funcionar corretamente.',
  invalidTitle: 'Este plugin tem uma declaração de compatibilidade inválida',
  invalidBody:
    'O intervalo de versões do LangBot declarado pelo plugin está malformado, então não é possível determinar a compatibilidade com a {{current}}. Ele pode não funcionar corretamente.',
  acknowledge:
    'Entendo que este plugin não declara compatibilidade com minha versão e quero instalá-lo mesmo assim',
  installAnyway: 'Instalar mesmo assim',
  installedIncompatibleBody:
    'O plugin declara LangBot {{range}}; você está usando a {{current}}. Ele continua em execução com as configurações atuais. Se apresentar problemas, atualize o plugin ou altere sua versão do LangBot.',
  installedInvalidBody:
    'O intervalo de versões do LangBot declarado pelo plugin está malformado; você está usando a {{current}}. Ele continua em execução com as configurações atuais.',
  githubRetryHint: 'O pacote será baixado e instalado novamente.',
  retrying: 'Reenviando…',
  noCompatibleVersion:
    'Nenhuma versão deste plugin é compatível com sua versão do LangBot ({{current}}), então ele ainda não pode ser instalado.',
  switchedVersion:
    'A versão {{requested}} do link não é compatível com sua versão do LangBot. Instalando a versão compatível {{version}} no lugar.',
  resolvingVersion: 'Procurando uma versão compatível…',
};
