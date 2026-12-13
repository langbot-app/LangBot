# Equipo de agentes

## Proyectos, tareas y colaboración

En **Mi trabajo** revisa entregas y excepciones. Quienes administran los recursos comparten el tablero de esta instalación. Los proyectos y las tareas son independientes de los equipos. Al crear una tarjeta puedes elegir un agente, un flujo de trabajo o un equipo. Crear la tarjeta no inicia la ejecución. Un agente trabaja por su cuenta y un flujo sigue los pasos definidos.

En un equipo, el líder puede decidir cómo repartir el trabajo, o los miembros pueden pasarse la tarea directamente dentro del grupo autorizado. El líder interviene si hay problemas. Una persona aprueba el resultado. Abre la ficha del procesador desde la lista de miembros para revisar su configuración.

## Ejecución y cola

Gestiona las repeticiones en las tareas programadas de Core. El límite de asignaciones del tablero y el límite del agente se aplican por separado. En el procesador, elige de 1 a 64 ejecuciones simultáneas o 0 para no limitar. Las llamadas al mismo agente en el mismo espacio de trabajo y proceso Core comparten el límite. El historial muestra la espera en cola, que cuenta para el tiempo máximo. Expande los eventos para ver resúmenes sin parámetros ni resultados de herramientas. Borrar la tarjeta conserva el historial de Core.

Las herramientas de chat se usan para equipos. Elige agentes independientes y flujos en el tablero. Usa un Runner compatible con `schedule.triggered`. Como miembro con sesión iniciada, crea una tarea de agente aislada en el programador de Core. Selecciona un agente del equipo y marca expresamente las herramientas para consultar equipos, crear tareas y asignarlas. La opción de todas las herramientas no concede acceso programado. Solo se pueden elegir equipos del propio agente. Pide una tarea principal por ejecución y la devolución inmediata del número AT. Esperar el resultado en ese turno puede bloquear la única plaza del agente. El complemento reúne los resultados en segundo plano y los revisas en el tablero.

El tablero permite de 1 a 8 asignaciones simultáneas (8 por defecto). Las tareas pendientes se inician al quedar una plaza libre. Cancelar la espera conserva la tarjeta. WebUI valida los enlaces a agentes, flujos y tareas programadas y aplica los permisos habituales.

## Diez herramientas de chat

Revisa los permisos de instalación. Habilita solo las herramientas necesarias para agentes de confianza y concede `plugin_tools` al Runner. Core proporciona los roles mediante `agent.context` a los Runners que leen sus instrucciones. El rol no concede acceso. Descubre los equipos y sus funciones antes de elegir un ID. Si hay dudas, pregunta al usuario. Activa los eventos del complemento en el bot receptor.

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
| `agent_team_accept_task` | Pedir la frase para aceptar |
| `agent_team_revise_task` | Pedir la frase para solicitar cambios |

Solo el remitente original puede confirmar en el mismo bot y chat. Revisa la entrega o los cambios y responde en **10 minutos** con una de las frases recibidas, sin añadir texto. Por ejemplo, `AT-002 ACCEPT 12AB34CD` o `AT-002 REVISE 12AB34CD`. Usa el código real de un solo uso. Una propuesta nueva reemplaza la anterior. Termina las subtareas vinculadas y espera las revisiones pendientes. Usa el tablero para resultados incompletos o entregas reasignadas desde el tablero. Los agentes programados no pueden confirmar.

Los avisos opcionales solo incluyen el número y el estado de la tarea. No se envían durante la depuración, sin origen fiable o si hace falta identificar un hilo. Si falta una confirmación de envío, comprueba el programador antes de repetirlo.
