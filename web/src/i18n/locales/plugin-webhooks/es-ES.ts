export default {
  title: 'URL de webhook',
  description:
    'Los sistemas externos pueden enviar eventos a estas URL y el plugin puede escribir a los usuarios de forma proactiva. Las URL son públicas; el plugin verifica a cada remitente.',
  loadFailed: 'No se pudieron cargar las URL de webhook',
  prefixHint:
    'El prefijo de la URL proviene de api.webhook_prefix; asegúrate de que los sistemas externos puedan acceder a él.',
  copy: 'Copiar URL',
  deliveries: 'Solicitudes recientes',
  noDeliveries: 'Aún no se ha recibido ninguna solicitud.',
  stats24h: 'Últimas 24 h: {{ok}} correctas · {{failed}} fallidas',
  lastAt: 'Última solicitud {{time}}',
  refresh: 'Actualizar',
  loadMore: 'Cargar más',
  failedOnly: 'Solo fallidas',
  sentCount: '{{count}} mensaje(s) enviado(s)',
  openInMonitoring: 'Ver en Monitorización',
  deliveriesFailed: 'No se pudieron cargar las solicitudes',
};
