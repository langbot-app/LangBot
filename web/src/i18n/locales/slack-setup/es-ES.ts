export default {
  permissionsHint:
    'Solicita permisos de mensajes, canales, usuarios, archivos y reacciones. Se suscribe a ediciones/eliminaciones, reacciones, membresía, actualizaciones de canales, App Home y eventos del ciclo de vida de la app; habilita callbacks de botones/formularios. Las respuestas en canales siguen requiriendo una @mención. Las apps existentes necesitan suscripciones actualizadas y reinstalación tras añadir permisos.',
  title: 'Configuración rápida de Slack',
  description:
    'Crea y configura una app de Slack, autoriza la instalación y luego rellena las credenciales del adaptador.',
  saveFirst: 'Primero crea el borrador del bot y luego abre este asistente.',
  generate: 'Generar tokens de configuración de la app',
  name: 'Nombre de la app',
  redirect: 'URL de retorno de OAuth',
  webhook: 'URL de Webhook',
  redirectHint:
    'Solo tu navegador necesita acceder a esta URL. Se admite HTTPS o http://localhost; no se necesita un webhook de eventos público.',
  webhookHint: 'Usa tu URL HTTPS pública y no modifiques la ruta /bots/….',
  create: 'Crear y configurar',
  creating: 'Creando y configurando la app…',
  authorizing: 'Completando la autorización…',
  waiting:
    'La app está configurada. Autoriza su instalación en Slack y vuelve aquí.',
  authorize: 'Autorizar en Slack',
  appTokenHint:
    'Socket Mode también necesita un App-Level Token. En Basic Information → App-Level Tokens, genera un token con connections:write y pégalo abajo.',
  openApp: 'Abrir ajustes de la app',
  failed: 'Error en la configuración:',
  appCreated:
    'Ya se creó una app. Reintentar crea otra app; puedes gestionar la existente en Slack:',
  retry: 'Iniciar una nueva configuración',
  success:
    'Autorización completada. Aplica las credenciales de abajo y luego guarda la configuración del bot.',
  apply: 'Rellenar la configuración del adaptador',
};
