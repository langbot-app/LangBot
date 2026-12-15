from ...authz import Permission
from ...context import RequestContext
from ....application.contracts import ApplicationAPIException
from .. import group


@group.group_class('onboarding', '/api/v1/onboarding/scenarios')
class OnboardingRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        async def execute(operation, context, inputs):
            try:
                result = await self.ap.application_api.execute('onboarding.scenario.' + operation, context, inputs)
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
            return self.success(data=result)

        @self.route('', methods=['GET'], auth_type=group.AuthType.USER_TOKEN, permission=Permission.RESOURCE_VIEW)
        async def list_scenarios(request_context: RequestContext):
            return await execute('list', request_context, {})

        @self.route(
            '/<scenario_id>/preview',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def preview(scenario_id: str, request_context: RequestContext):
            return await execute(
                'preview', request_context, {**await group.require_json_object(), 'scenario_id': scenario_id}
            )

        @self.route(
            '/<scenario_id>/apply',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def apply(scenario_id: str, request_context: RequestContext):
            return await execute(
                'apply', request_context, {**await group.require_json_object(), 'scenario_id': scenario_id}
            )
