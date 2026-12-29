# Equipo de agentes

## Proyectos, tareas y colaboración

El identificador oficial es `langbot-team/AgentTeam`. Si la instalación anterior tiene otro autor, espera a que terminen las tareas en cola y en curso, guarda los resultados y desactiva esa instalación sin eliminarla. Instala el paquete oficial por separado y confirma los permisos. El tablero, los directorios y los permisos no se transfieren automáticamente.

Tras actualizar, concede a esta instalación `agent.delegation.submit` y `agent.delegation.receipt`. Core recibe directamente los nuevos encargos para agentes. Si el complemento se reinicia o se pierde la respuesta, el tablero consulta el estado y el resultado de la misma ejecución. Los flujos y las tareas ya programadas siguen en el planificador.

Quienes administran los recursos comparten el tablero de esta instalación. Los proyectos y las tareas son independientes de los equipos. Elige un agente, un flujo de trabajo o un equipo. Tras crear la tarjeta, inicia el trabajo por separado.

El líder puede revisar cada ronda y decidir el siguiente paso. Si se permite el traspaso directo, los miembros se reparten el trabajo dentro del grupo autorizado y consultan al líder ante una excepción. El líder revisa los resultados y puede pedir correcciones hasta el límite configurado. Las tareas se marcan como completadas automáticamente cuando terminan con éxito.

## Estado de la tarea

En los detalles puedes elegir Pendiente (`todo`), En curso (`in_progress`) o Completada (`done`). Cambiar el estado solo actualiza el tablero. No inicia, reintenta ni cancela ejecuciones, tampoco crea registros de ejecución ni envía avisos. El estado queda bloqueado mientras la tarea está en cola, se está enviando o ejecutando, el equipo sigue trabajando o el líder tiene comentarios pendientes. Marcarla como completada conserva el historial, incluidos los fallos.

## Ejecución y cola

Gestiona las repeticiones en las tareas programadas de Core. El límite de asignaciones del tablero y el límite del agente se aplican por separado. En el procesador, elige de 1 a 64 ejecuciones simultáneas o 0 para no limitar. Las llamadas al mismo agente en el mismo espacio de trabajo y proceso Core comparten el límite. El historial muestra la espera en cola, que cuenta para el tiempo máximo. Expande los eventos para ver resúmenes sin parámetros ni resultados de herramientas. Borrar la tarjeta conserva el historial de Core.

Las herramientas de chat se usan para equipos. Elige agentes independientes y flujos en el tablero. Usa un Runner compatible con `schedule.triggered`. Como miembro con sesión iniciada, crea una tarea de agente aislada en el programador de Core. Selecciona un agente del equipo y marca expresamente las herramientas para consultar equipos, crear tareas y asignarlas. La opción de todas las herramientas no concede acceso programado. Solo se pueden elegir equipos del propio agente. Pide una tarea principal por ejecución y la devolución inmediata del número AT. Esperar el resultado en ese turno puede bloquear la única plaza del agente. El complemento reúne los resultados en segundo plano y actualiza el tablero.

El tablero permite de 1 a 8 asignaciones simultáneas (8 por defecto). Las tareas pendientes se inician al quedar una plaza libre. Cancelar la espera conserva la tarjeta. WebUI valida los enlaces a agentes, flujos y tareas programadas y aplica los permisos habituales.

## Usar herramientas de otros plugins en tareas del equipo

Concede `schedule.plugin_tools` a Agent Team. Añade a `delegated_plugin_tools` una entrada `author/plugin:tool_name` por herramienta, por ejemplo `example/Notes:find_note`. La lista comienza vacía y admite hasta 25 entradas. Usa versiones compatibles de Core, SDK y Plugin Runtime. Los SDK anteriores omiten estas solicitudes.

El proveedor del mismo espacio debe declarar el nombre en `spec.permissions.scheduled_tools`. Selecciona la herramienta explícitamente para cada agente y concede `plugin_tools` a su Runner. La selección automática no autoriza tareas programadas. Se aplica al líder y los miembros del equipo. Las tarjetas de agentes independientes y de flujos de trabajo mantienen sus propias selecciones.

LongTermMemory y PowerContext aíslan la memoria por tarjeta de forma predeterminada. Para compartirla, elige el mismo proyecto y activa **Shared in project** en **Memory** en cada tarjeta de confianza antes de asignarla. Puedes mantener los entornos de ejecución separados. Compartir solo el entorno no comparte la memoria. Ambos complementos usan el ámbito verificado por el Host. La recuperación automática se configura con `auto_recall_enabled` y `auto_recall`, respectivamente. Requiere `agent.context` y `agent.context.query` para el complemento y acceso del miembro a su herramienta de lectura.

## Ocho herramientas de chat

Revisa los permisos de instalación. Habilita solo las herramientas necesarias para agentes de confianza y concede `plugin_tools` al Runner. Core proporciona los roles mediante `agent.context` a los Runners que leen sus instrucciones. El rol no concede acceso. Descubre los equipos y sus funciones antes de elegir un ID. Si hay dudas, pregunta al usuario.

| Herramienta | Uso |
| --- | --- |
| `agent_team_list_teams` | Consultar equipos disponibles y miembros |
| `agent_team_create_task` | Crear una tarea |
| `agent_team_create_subtask` | Crear una subtarea independiente |
| `agent_team_supplement_task` | Completar las instrucciones antes de empezar |
| `agent_team_dispatch_task` | Ejecutar por petición expresa |
| `agent_team_list_tasks` | Ver mis tareas de este chat y filtrar con `needs_me` |
| `agent_team_get_task` | Consultar progreso y entregas disponibles |
| `agent_team_comment_task` | Comentar en el tablero y, si está activado, solicitar revisión al líder |

Los avisos opcionales solo incluyen el número y el estado de la tarea. No se envían durante la depuración, sin origen fiable o si hace falta identificar un hilo. Si falta una confirmación de envío, comprueba el programador antes de repetirlo.
