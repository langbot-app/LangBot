# Base de conocimiento WeKnora

Busca, sube y elimina documentos en una base de conocimiento WeKnora.

Genera una clave en Ajustes → Claves API de WeKnora. Copia el ID de la URL de la base de conocimiento existente. En LangBot, crea una base con este motor e introduce la URL de la API, la clave y el ID. Selecciónala en el flujo de chat. Los documentos se pueden buscar una vez procesados.

En una red Docker compartida usa el nombre del servicio, no localhost: `http://weknora-app:8080/api/v1`.
