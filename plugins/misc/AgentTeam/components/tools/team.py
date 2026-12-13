import json

from langbot_plugin.api.definition.components.tool.tool import Tool


class TeamTool(Tool):
    action: str

    async def call(self, params, session, query_id):
        try:
            result = await self.plugin.call_team_tool(self.action, params, session)
            return json.dumps({'ok': True, **result}, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False)
        except Exception:
            return json.dumps({'ok': False, 'error': 'Host unavailable. Check task status before retrying.'})


class ListTeams(TeamTool):
    action = 'list_teams'


class ListTasks(TeamTool):
    action = 'list_tasks'


class GetTask(TeamTool):
    action = 'get_task'


class CreateTask(TeamTool):
    action = 'create_task'


class CreateSubtask(TeamTool):
    action = 'create_subtask'


class CommentTask(TeamTool):
    action = 'comment_task'


class DispatchTask(TeamTool):
    action = 'dispatch_task'


class AcceptTask(TeamTool):
    action = 'accept_task'


class ReviseTask(TeamTool):
    action = 'revise_task'


class SupplementTask(TeamTool):
    action = 'supplement_task'
