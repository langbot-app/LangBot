"""What the "use LangBot" step offers: Workspace operations and a few execution operations.

Execution operations that have a step of their own (models, tools, messages,
memory, knowledge search) are left to that step.
"""

from .execution import ExecutionAPI
from .granted_operations import _clean_input_schema
from .operation_docs import DOMAINS, get_operation_doc
from ..authz import has_permission
from ..context import PrincipalType

_STORAGE = {'zh_Hans': '存储', 'en_US': 'Storage'}
_MODEL = {'zh_Hans': '模型', 'en_US': 'Model'}
_KNOWLEDGE = {'zh_Hans': '知识库', 'en_US': 'Knowledge base'}
_BOT = {'zh_Hans': '机器人', 'en_US': 'Bot'}
_SYSTEM = {'zh_Hans': '系统', 'en_US': 'System'}

# action: (group, zh label, en label, summary)
EXECUTION = {
    'get_binary_storage': (_STORAGE, '读取存储', 'Read storage', 'Read a stored value by its key.'),
    'set_binary_storage': (_STORAGE, '写入存储', 'Write storage', 'Store a value under a key.'),
    'delete_binary_storage': (_STORAGE, '删除存储', 'Delete from storage', 'Delete a stored value.'),
    'get_binary_storage_keys': (_STORAGE, '列出存储的键', 'List storage keys', 'List the keys that hold a value.'),
    'invoke_embedding': (_MODEL, '文本转向量', 'Embed text', 'Turn texts into vectors.'),
    'invoke_rerank': (_MODEL, '重排', 'Rerank', 'Order documents by how well they answer a question.'),
    'get_llm_models': (_MODEL, '列出对话模型', 'List chat models', 'List the chat models of this workspace.'),
    'list_knowledge_bases': (_KNOWLEDGE, '列出知识库', 'List knowledge bases', 'List knowledge bases.'),
    'list_parsers': (_KNOWLEDGE, '列出解析器', 'List parsers', 'List document parsers.'),
    'vector_search': (_KNOWLEDGE, '检索向量', 'Search vectors', 'Search a vector collection.'),
    'vector_upsert': (_KNOWLEDGE, '写入向量', 'Write vectors', 'Add or replace vectors of a collection.'),
    'vector_delete': (_KNOWLEDGE, '删除向量', 'Delete vectors', 'Delete vectors of a collection.'),
    'vector_list': (_KNOWLEDGE, '列出向量', 'List vectors', 'List the vectors of a collection.'),
    'get_bots': (_BOT, '列出机器人', 'List bots', 'List the bots of this workspace.'),
    'get_bot_info': (_BOT, '查看机器人', 'Get bot', 'Read one bot without its credentials.'),
    'get_box_status': (_SYSTEM, '沙箱状态', 'Sandbox status', 'Whether the sandbox is available.'),
    'get_langbot_version': (_SYSTEM, 'LangBot 版本', 'LangBot version', 'The running LangBot version.'),
}


def _application_api(ap):
    api = getattr(ap, 'application_api', None)
    if api is None:
        from .api import ApplicationAPI

        api = ApplicationAPI(ap)
    return api


def step_operations(ap, context=None) -> list[dict]:
    """Operations a step may use. With an editor's context, also whether they may add it."""
    rows = []
    for item in ExecutionAPI(ap).workflow_catalog():
        docs = EXECUTION.get(item['id'].removeprefix('execution.'))
        if docs is None:
            continue
        group, zh, en, summary = docs
        rows.append(
            {
                'id': item['id'],
                'group': group,
                'label': {'zh_Hans': zh, 'en_US': en},
                'summary': summary,
                'risk': 'write' if item['side_effect'] and not item['id'].startswith('execution.invoke_') else 'read',
                # Asking a model changes nothing, so test runs really do it.
                'side_effect': item['side_effect'] and not item['id'].startswith('execution.invoke_'),
                'input_schema': item['input_schema'],
                'grantable': True,
            }
        )
    for name, spec in sorted(getattr(_application_api(ap), '_operations', {}).items()):
        doc = get_operation_doc(name, side_effect=spec.side_effect)
        if doc.exposure != 'all' or spec.streaming:
            continue
        if spec.principals is not None and PrincipalType.PROCESSOR not in spec.principals:
            continue
        rows.append(
            {
                'id': name,
                'group': DOMAINS.get(doc.domain, {}).get('label')
                or {'zh_Hans': doc.domain, 'en_US': doc.domain.capitalize()},
                'label': doc.label,
                'summary': doc.summary,
                'risk': doc.risk,
                'side_effect': spec.side_effect,
                'input_schema': _clean_input_schema(spec),
                'grantable': context is None or has_permission(context, spec.permission),
            }
        )
    return rows
