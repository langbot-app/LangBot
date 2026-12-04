export default {
  tab: 'Menú personalizado',
  title: 'Menú personalizado de la cuenta oficial',
  description:
    'Edita los botones de la parte inferior del chat de la cuenta oficial. Una vez conectada la cuenta a LangBot, WeChat desactiva los menús editados en su consola web, así que publícalos desde aquí.',
  status: {
    published: 'Publicado',
    outOfSync: 'Cambios sin sincronizar',
    unpublished: 'No sincronizado con WeChat',
    unknown: 'Estado de publicación desconocido',
  },
  actions: {
    import: 'Importar desde WeChat',
    importing: 'Importando…',
    save: 'Guardar',
    saving: 'Guardando…',
    more: 'Más acciones',
    deleteRemote: 'Eliminar el menú en WeChat',
    refresh: 'Actualizar estado de sincronización',
    addTop: 'Añadir menú',
    addSub: 'Añadir subbotón',
    saveAndSync: 'Guardar y sincronizar con WeChat',
    addTopFull: 'Añadir menú de nivel superior',
    deleteTop: 'Eliminar este menú',
    deleteSub: 'Eliminar este subbotón',
    moveUp: 'Subir',
    moveDown: 'Bajar',
  },
  unsaved: 'Cambios sin guardar',
  botDisabled:
    'El bot está desactivado. Actívalo para importar, sincronizar o eliminar el menú en WeChat; aún puedes editar y guardar aquí.',
  validationSummary:
    '{{count}} botón(es) requieren atención antes de poder sincronizar el menú con WeChat.',
  structure: {
    title: 'Estructura del menú',
    hint: 'Haz clic en un botón para editarlo; usa las flechas para reordenar.',
    needsFix: 'Requiere atención',
    subFull: 'Subbotones completos (máx. {{max}})',
    topFull: 'Menús de nivel superior completos (máx. {{max}})',
  },
  empty: {
    title: 'Aún no hay menú',
    description:
      'Importa el menú que ya tenías en WeChat o empieza desde cero. Hasta 3 botones de nivel superior, cada uno con hasta 5 subbotones.',
  },
  preview: {
    title: 'Vista previa',
    hint: 'Haz clic en un botón de la vista previa para ver lo que recibirán los usuarios.',
    welcome: 'Hola, ¿en qué puedo ayudarte?',
    clickedReply: '(Al tocar "{{name}}" se responde automáticamente)',
    clickedAi:
      '(Al tocar "{{name}}" se envía este mensaje en nombre del usuario)',
    aiReply: 'La IA responde a este mensaje usando tu configuración de chat.',
    opensUrl: 'Abre la página web: {{url}}',
    opensMiniprogram: 'Abre el miniprograma: {{appid}}',
    eventSent:
      'Envía el evento {{key}}, gestionado por el procesador vinculado en el enrutamiento de eventos.',
    empty: '(vacío)',
  },
  editor: {
    title: 'Ajustes del botón',
    noSelection:
      'Selecciona un botón en la estructura del menú o en la vista previa para editarlo.',
    name: 'Nombre del botón',
    nameBytes: '{{used}}/{{max}} bytes (un carácter chino ocupa unos 3 bytes)',
    type: 'Al tocar',
    topLevel: 'Menú de nivel superior',
    subLevel: 'Subbotón',
    defaultTopName: 'Menú {{n}}',
    defaultSubName: 'Elemento {{n}}',
    subButtons: 'Subbotones ({{count}}/{{max}})',
    groupHint:
      'Al tocar un menú de nivel superior se abren sus subbotones y no se activa nada más. Añade, reordena y elimina subbotones en la estructura del menú.',
  },
  types: {
    group: {
      label: 'Abrir subbotones',
      description: 'Agrupa varios botones bajo un menú',
    },
    view: { label: 'Abrir página web', description: 'Ir a una URL' },
    miniprogram: {
      label: 'Abrir miniprograma',
      description: 'Abrir una página de un miniprograma vinculado',
    },
    reply: {
      label: 'Responder con texto fijo',
      description: 'Responde con un texto predefinido, sin llamar a la IA',
    },
    ai: {
      label: 'Dejar que la IA responda',
      description: 'Envía un mensaje en nombre del usuario y la IA lo responde',
    },
    event: {
      label: 'Activar evento (avanzado)',
      description:
        'Lo gestiona un Agent o un plugin mediante el enrutamiento de eventos',
    },
    unsupported: {
      label: 'Tipo no compatible',
      description:
        'Botones de noticias, imágenes y otros materiales de la consola de WeChat; cambia a otro tipo',
    },
  },
  fields: {
    url: 'URL',
    urlPlaceholder: 'https://example.com',
    appid: 'AppID del miniprograma',
    appidPlaceholder: 'wx1234567890abcdef',
    pagepath: 'Ruta de la página del miniprograma',
    pagepathPlaceholder: 'pages/index/index',
    fallbackUrl: 'Página web alternativa',
    fallbackUrlHint:
      'Los clientes de WeChat antiguos que no pueden abrir miniprogramas abren esta URL en su lugar.',
    replyText: 'Texto de respuesta',
    replyTextPlaceholder: 'p. ej. Abrimos de lunes a viernes, de 9:00 a 18:00',
    replyTextHint:
      'Los usuarios reciben este texto justo después de tocar, sin consumir créditos de IA.',
    aiText: 'Mensaje enviado a la IA',
    aiTextPlaceholder: 'p. ej. Cuéntame sobre tus productos',
    aiTextHint:
      'LangBot lo trata como un mensaje del usuario y deja que el pipeline de chat o el Agent actual lo responda.',
    eventKey: 'Clave del evento',
    eventKeyPlaceholder: 'ORDER_QUERY',
    eventKeyHint:
      'Al tocar se emite un evento platform.specific (officialaccount.CLICK) cuyo EventKey es este valor. Añade un enlace en Configuración → Enrutamiento de eventos y filtra por EventKey para entregarlo a un Agent.',
    copyFilter: 'Copiar filtro',
    filterCopied: 'Filtro copiado',
  },
  errors: {
    nameRequired: 'Introduce un nombre de botón',
    nameTooLong: 'El nombre es demasiado largo',
    urlInvalid: 'La URL debe empezar por http:// o https://',
    urlTooLong: 'La URL no debe superar los 1024 bytes',
    appidRequired: 'Introduce el AppID del miniprograma',
    pagepathRequired: 'Introduce la ruta de la página del miniprograma',
    textRequired: 'Introduce el texto',
    textTooLong: 'El texto no debe superar los 2000 caracteres',
    keyRequired: 'Introduce una clave de evento',
    keyReserved: 'La clave del evento no debe empezar por lb:',
    keyTooLong: 'La clave del evento no debe superar los 128 bytes',
    groupEmpty: 'Añade al menos un subbotón',
    unsupported: 'Cambia a un tipo de botón compatible',
  },
  importConfirm: {
    title: '¿Reemplazar el menú actual por el de WeChat?',
    confirm: 'Importar',
    description:
      'Lee el menú actual de la cuenta oficial (incluido uno editado en la consola web y desactivado por WeChat) y lo guarda en LangBot, reemplazando el menú de aquí. Solo llega a WeChat después de que hagas clic en Guardar y sincronizar con WeChat.',
  },
  deleteConfirm: {
    title: '¿Eliminar el menú en WeChat?',
    description:
      'El chat de la cuenta oficial ya no mostrará ningún menú. El menú guardado en LangBot se conserva y se puede volver a publicar.',
    confirm: 'Eliminar',
  },
  toasts: {
    saved: 'Menú guardado',
    imported:
      'Importado y guardado en LangBot. Revísalo y luego haz clic en Guardar y sincronizar con WeChat.',
    importedEmpty: 'La cuenta no tiene ningún menú ahora mismo',
    importWarnings: '{{count}} botón(es) necesitan cambios',
    deleted: 'Se eliminó el menú en WeChat',
    saveFailed: 'Error al guardar el menú',
    importFailed: 'Error al importar',
    deleteFailed: 'Error al eliminar',
    savedBotDisabled:
      'Guardado. Activa el bot y guarda de nuevo para sincronizarlo con WeChat.',
    savedNotSynced:
      'Guardado en LangBot, pero aún no se puede sincronizar con WeChat',
    synced: 'Guardado y sincronizado con WeChat',
    syncFailed: 'Guardado en LangBot, pero falló la sincronización con WeChat',
  },
  wechatErrors: {
    credentials:
      'El AppID o el AppSecret son incorrectos. Revisa la configuración del bot.',
    ipWhitelist:
      'La IP de salida del servidor de LangBot no está en la lista blanca de IP de la cuenta. Copia las direcciones de "Lista blanca de IP" en la pestaña Configuración y añádelas a la lista blanca de IP de la API en la plataforma para desarrolladores de WeChat.',
    unauthorized:
      'Esta cuenta no tiene permiso para la API de menú personalizado. Las cuentas de suscripción sin verificar normalmente no lo tienen; las cuentas de servicio y las de suscripción verificadas sí.',
    url: 'Una URL no es válida. Revisa las URL de tus botones.',
    buttonCount: 'El número de botones supera los límites de WeChat.',
    buttonName: 'El nombre de un botón es demasiado largo.',
    buttonKey: 'Una clave de evento no cumple los límites de WeChat.',
    miniprogram:
      'El miniprograma no está vinculado a esta cuenta. Vincúlalo primero en la consola de WeChat.',
    noMenu: 'La cuenta no tiene ningún menú publicado a través de la API.',
    generic: 'WeChat devolvió el error {{errcode}}: {{errmsg}}',
  },
};
