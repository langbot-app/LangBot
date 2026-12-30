from pathlib import PurePath
from zipfile import BadZipFile
from urllib.parse import quote

import quart

from .....application import ApplicationAPIException
from ......rag.errors import KnowledgeUploadUnavailable
from ......rag.knowledge.document_images import InvalidImage
from ......rag.knowledge.vector_index import VectorIndexConflict
from ......storage.artifacts import ArtifactError

from ....authz import Permission, has_permission
from ....service.config_revision import ConfigConflict
from ....context import RequestContext
from ......operation_trace import service as settings_service
from ... import group


@group.group_class('knowledge_base', '/api/v1/knowledge/bases')
class KnowledgeBaseRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        @self.route(
            '',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def handle_knowledge_bases(request_context: RequestContext) -> quart.Response:
            knowledge_bases = await self.ap.knowledge_service.get_knowledge_bases(
                request_context,
                include_secret=has_permission(request_context, Permission.RESOURCE_MANAGE),
            )
            return self.success(data={'bases': knowledge_bases})

        @self.route(
            '',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def create_knowledge_base(request_context: RequestContext) -> quart.Response:
            json_data = await group.require_json_object()
            try:
                knowledge_base_uuid = await self.ap.knowledge_service.create_knowledge_base(
                    request_context,
                    json_data,
                )
            except ValueError as e:
                return self.http_status(400, -1, str(e))
            return self.success(data={'uuid': knowledge_base_uuid})

        @self.route(
            '/<knowledge_base_uuid>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def get_specific_knowledge_base(
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> quart.Response:
            knowledge_base = await self.ap.knowledge_service.get_knowledge_base(
                request_context,
                knowledge_base_uuid,
                include_secret=has_permission(request_context, Permission.RESOURCE_MANAGE),
            )
            if knowledge_base is None:
                return self.http_status(404, 'resource_not_found', 'knowledge base not found')
            return self.success(data={'base': knowledge_base})

        @self.route(
            '/<knowledge_base_uuid>',
            methods=['DELETE', 'PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def mutate_specific_knowledge_base(
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> quart.Response:
            # Name the knowledge base and, on update, record which settings moved
            # instead of only "a knowledge base was changed".
            quart.g.operation_log_resource_id = knowledge_base_uuid
            if quart.request.method == 'PUT':
                json_data = await quart.request.json
                try:
                    previous = await self.ap.knowledge_service.get_knowledge_base(
                        request_context,
                        knowledge_base_uuid,
                        include_secret=True,
                    )
                except Exception:
                    previous = None
                try:
                    expected = quart.request.headers.get('X-LangBot-Config-Revision')
                    options = {'expected_revision': expected} if expected is not None else {}
                    revision = await self.ap.knowledge_service.update_knowledge_base(
                        request_context,
                        knowledge_base_uuid,
                        json_data,
                        **options,
                    )
                except ConfigConflict:
                    return self.http_status(
                        409, 'config_conflict', 'Knowledge base changed. Reload before saving again.'
                    )
                except VectorIndexConflict as exc:
                    return self.http_status(exc.status_code, exc.code, str(exc))
                except ValueError as e:
                    return self.http_status(400, -1, str(e))
                changes = settings_service.changed_fields(
                    previous if isinstance(previous, dict) else {},
                    json_data if isinstance(json_data, dict) else {},
                    ignore=('uuid', 'created_at', 'updated_at'),
                )
                rule = settings_service.ACTION_RULES_BY_ACTION.get('knowledge_base_update')
                quart.g.operation_log_changes = changes
                if rule is not None and changes:
                    quart.g.operation_log_summary = settings_service.build_summary(rule, changes)
                return self.success(
                    data={'uuid': knowledge_base_uuid, **({'revision': revision} if expected is not None else {})}
                )
            try:
                await self.ap.knowledge_service.delete_knowledge_base(request_context, knowledge_base_uuid)
            except VectorIndexConflict as exc:
                return self.http_status(exc.status_code, exc.code, str(exc))
            return self.success({})

        async def vector_index_operation(knowledge_base_uuid, request_context, *, write):
            payload = await group.require_json_object() if write else {}
            payload['kb_uuid'] = knowledge_base_uuid
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.vector_index.set' if write else 'knowledge.vector_index.get', request_context, payload
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            response = self.success(data=result)
            response.headers['Cache-Control'] = 'private, no-store'
            return response

        @self.route(
            '/<knowledge_base_uuid>/vector-index',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def read_vector_index(knowledge_base_uuid: str, request_context: RequestContext):
            return await vector_index_operation(knowledge_base_uuid, request_context, write=False)

        @self.route(
            '/<knowledge_base_uuid>/vector-index',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def update_vector_index(knowledge_base_uuid: str, request_context: RequestContext):
            return await vector_index_operation(knowledge_base_uuid, request_context, write=True)

        @self.route(
            '/<knowledge_base_uuid>/files',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def get_knowledge_base_files(
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> str:
            files = await self.ap.knowledge_service.get_files_by_knowledge_base(
                request_context,
                knowledge_base_uuid,
            )
            return self.success(data={'files': files})

        @self.route(
            '/<knowledge_base_uuid>/files',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def add_knowledge_base_file(
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> str:
            json_data = await group.require_json_object()
            file_id = json_data.get('file_id')
            if not file_id:
                return self.http_status(400, -1, 'File ID is required')
            convert = json_data.get('convert_to_markdown', True)
            if not isinstance(convert, bool):
                return self.http_status(400, 'invalid_input', 'convert_to_markdown must be a boolean')
            try:
                task_id, file_uuid = await self.ap.knowledge_service.store_file_with_identity(
                    request_context,
                    knowledge_base_uuid,
                    file_id,
                    convert_to_markdown=convert,
                )
            except (InvalidImage, KnowledgeUploadUnavailable, VectorIndexConflict) as exc:
                return self.http_status(exc.status_code, exc.code, str(exc))
            except ArtifactError as exc:
                return self.http_status(exc.status_code, exc.error_code, str(exc))
            except BadZipFile:
                return self.http_status(
                    400, 'invalid_input', 'Cannot read this ZIP file. Recreate the archive and try again.'
                )
            except ValueError:
                return self.http_status(400, 'invalid_input', 'Invalid or unsupported document upload.')
            return self.success({'task_id': task_id, **({'file_uuid': file_uuid} if file_uuid else {})})

        async def document_operation(action, context, kb_id, *, file_id=None, version=None, has_body=False):
            payload = await group.require_json_object() if has_body else {}
            payload['kb_uuid'] = kb_id
            if file_id is not None:
                payload['file_id'] = file_id
                quart.g.operation_log_resource_id = file_id
            if version is not None:
                payload['version'] = version
            try:
                result = await self.ap.application_api.execute(f'knowledge.document.{action}', context, payload)
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            response = self.success(data=result)
            response.headers['Cache-Control'] = 'private, no-store'
            return response

        @self.route(
            '/<knowledge_base_uuid>/images',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upload_image(knowledge_base_uuid: str, request_context: RequestContext):
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.image.create',
                    request_context,
                    {'kb_uuid': knowledge_base_uuid, 'content': await quart.request.get_data(cache=False)},
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            return self.success(data=result)

        @self.route(
            '/<knowledge_base_uuid>/images/<artifact_id>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def read_image(knowledge_base_uuid: str, artifact_id: str, request_context: RequestContext):
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.image.get',
                    request_context,
                    {
                        'kb_uuid': knowledge_base_uuid,
                        'artifact_id': artifact_id,
                        'file_id': quart.request.args.get('file_id'),
                    },
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            return quart.Response(
                result['content'],
                mimetype=result['mime_type'],
                headers={
                    'Cache-Control': 'private, no-store',
                    'X-Content-Type-Options': 'nosniff',
                    'Content-Security-Policy': 'sandbox',
                },
            )

        @self.route(
            '/<knowledge_base_uuid>/documents',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def create_document(knowledge_base_uuid: str, request_context: RequestContext):
            return await document_operation('create', request_context, knowledge_base_uuid, has_body=True)

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/document',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def read_document(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            return await document_operation('get', request_context, knowledge_base_uuid, file_id=file_id)

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/document',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def save_document(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            return await document_operation(
                'save', request_context, knowledge_base_uuid, file_id=file_id, has_body=True
            )

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/versions',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def list_document_versions(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            return await document_operation('versions', request_context, knowledge_base_uuid, file_id=file_id)

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/versions/<int:version>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def read_document_version(
            knowledge_base_uuid: str, file_id: str, version: int, request_context: RequestContext
        ):
            return await document_operation(
                'version', request_context, knowledge_base_uuid, file_id=file_id, version=version
            )

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/versions/<int:version>/restore',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def restore_document_version(
            knowledge_base_uuid: str, file_id: str, version: int, request_context: RequestContext
        ):
            return await document_operation(
                'restore', request_context, knowledge_base_uuid, file_id=file_id, version=version, has_body=True
            )

        @self.route(
            '/<knowledge_base_uuid>/files/artifact',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def add_knowledge_artifact(knowledge_base_uuid: str, request_context: RequestContext):
            payload = await quart.request.json
            if not isinstance(payload, dict):
                return self.http_status(400, 'invalid_input', 'Expected an object')
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.file.store_artifact',
                    request_context,
                    {**payload, 'kb_uuid': knowledge_base_uuid},
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            return self.success({'task_id': result})

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/original',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def read_original(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.file.original', request_context, {'kb_uuid': knowledge_base_uuid, 'file_id': file_id}
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            name, content = result['metadata']['name'], result['content']
            suffix = PurePath(name).suffix.lower()
            media_type = 'application/octet-stream'
            if suffix in ('.md', '.markdown'):
                media_type = 'text/markdown'
            elif suffix == '.txt':
                media_type = 'text/plain'
            elif suffix == '.pdf' and content.startswith(b'%PDF-'):
                media_type = 'application/pdf'
            return quart.Response(
                content,
                mimetype=media_type,
                headers={
                    'Content-Disposition': "attachment; filename*=UTF-8''" + quote(name, safe=''),
                    'Cache-Control': 'private, no-store',
                    'X-Content-Type-Options': 'nosniff',
                    'Content-Security-Policy': 'sandbox',
                },
            )

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>/chunks',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def list_chunks(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            try:
                limit = int(quart.request.args.get('limit', '20'))
                offset = int(quart.request.args.get('offset', '0'))
            except ValueError:
                return self.http_status(400, 'invalid_input', 'Expected integer pagination parameters')
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.file.chunks',
                    request_context,
                    {'kb_uuid': knowledge_base_uuid, 'file_id': file_id, 'limit': limit, 'offset': offset},
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            response = self.success(data=result)
            response.headers['Cache-Control'] = 'private, no-store'
            return response

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>',
            methods=['PATCH'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def rename_knowledge_file(knowledge_base_uuid: str, file_id: str, request_context: RequestContext):
            quart.g.operation_log_resource_id = file_id
            payload = await group.require_json_object()
            try:
                result = await self.ap.application_api.execute(
                    'knowledge.file.rename',
                    request_context,
                    {**payload, 'kb_uuid': knowledge_base_uuid, 'file_id': file_id},
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            return self.success(data=result)

        @self.route(
            '/<knowledge_base_uuid>/files/<file_id>',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def delete_specific_file_in_kb(
            file_id: str,
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> str:
            await self.ap.knowledge_service.delete_file(request_context, knowledge_base_uuid, file_id)
            return self.success({})

        @self.route(
            '/<knowledge_base_uuid>/retrieve',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def retrieve_knowledge_base(
            knowledge_base_uuid: str,
            request_context: RequestContext,
        ) -> str:
            json_data = await group.require_json_object()
            query = json_data.get('query')

            if not isinstance(query, str) or not query.strip():
                return self.http_status(400, -1, 'Query is required and cannot be empty')

            # Extract retrieval_settings to allow dynamic control over Knowledge Engine behavior (e.g. top_k, filters)
            retrieval_settings = json_data.get('retrieval_settings')
            if retrieval_settings is None:
                retrieval_settings = {}
            elif not isinstance(retrieval_settings, dict):
                return self.http_status(400, -1, 'retrieval_settings must be a JSON object')
            if 'filters' in retrieval_settings and retrieval_settings['filters'] is not None:
                if not isinstance(retrieval_settings['filters'], dict):
                    return self.http_status(400, -1, 'retrieval_settings.filters must be a JSON object')
            if 'top_k' in retrieval_settings and retrieval_settings['top_k'] is not None:
                top_k = retrieval_settings['top_k']
                if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
                    return self.http_status(400, -1, 'retrieval_settings.top_k must be a positive integer')
            results = await self.ap.knowledge_service.retrieve_knowledge_base(
                request_context,
                knowledge_base_uuid,
                query,
                retrieval_settings,
            )
            return self.success(data={'results': results})
