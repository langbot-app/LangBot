"""Opt-in checks for a Linux host supporting Docker and nsjail."""

import os
import pytest
import httpx
from tests.e2e.test_workflow_e2e import _start_langbot, _bootstrap_workspace, _code_graph, _data, WORKFLOWS


@pytest.mark.skipif(
    os.environ.get('LANGBOT_TEST_SHORT_TASK_BACKENDS') != '1',
    reason='requires both real Docker and nsjail backends on one Linux host',
)
def test_stateless_workflow_uses_selected_backend_before_each_run(tmp_path, unused_tcp_port):
    """Calibrate both backend probe arms against one actual Workflow and Workspace."""
    process = _start_langbot(tmp_path, unused_tcp_port, enable_box=True)
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{unused_tcp_port}', timeout=60.0, trust_env=False) as client:
            headers = _bootstrap_workspace(client, 'short-task@example.com')['owner_headers']
            graph = _code_graph()
            # On these fixtures only Docker has /.dockerenv. Check dispatch in
            # the executed code as well as the result and Runtime cleanup.
            graph['nodes'][1]['config']['code'] = (
                "import os\nreturn {'length': len(inputs['text']), 'upper': inputs['text'].upper(), "
                "'engine': 'docker' if os.path.isfile('/.dockerenv') else 'nsjail'}"
            )
            graph['nodes'][1]['config']['outputs'].append('engine')
            graph['nodes'][2]['config']['text'] = '{{code.length}}:{{code.upper}}:{{code.engine}}'
            created = _data(client.post(WORKFLOWS, headers=headers, json={'name': 'Short task', 'graph': graph}))
            assert not created['issues'], created['issues']
            workflow_url = f'{WORKFLOWS}/{created["workflow"]["uuid"]}'
            for backend in ('docker', 'nsjail', 'docker'):
                _data(client.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': backend}))
                run = _data(client.post(f'{workflow_url}/test', headers=headers, json={'text': 'hello'}))
                assert run['status'] == 'completed', run.get('error')
                assert run['replies'] == [f'5:HELLO:{backend}']
                assert _data(client.get('/api/v1/box/sessions', headers=headers)) == []
    finally:
        process.stop()
