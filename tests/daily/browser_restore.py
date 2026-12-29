"""Prepare two dormant local installations and verify their data after UI recovery."""

from contextlib import chdir, closing, contextmanager
from pathlib import Path
import sqlite3
import time

from langbot_plugin.utils.packaging import build_plugin_package

from tests.daily.browser_pluginpages import _delivery_package
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import install_plugin


DESK = 'e2e/DeliveryDesk'
FAQ = 'RockChinQ/FAQManager'
BASE = '/api/v1/plugins/'


def _ready(client):
    deadline = time.monotonic() + 45
    while True:
        plugins = api(client.get('/api/v1/plugins'))['plugins']
        ready = {
            (meta['author'], meta['name'])
            for p in plugins
            if p['status'] == 'initialized'
            for meta in [p['manifest']['manifest']['metadata']]
        }
        if all(tuple(name.split('/')) in ready for name in (DESK, FAQ)):
            return
        assert time.monotonic() < deadline, 'The local plugin fixtures did not initialize'
        time.sleep(0.2)


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    install_plugin(client, token, _delivery_package(tmp_path), 'plugin:' + DESK)
    with chdir(Path(__file__).resolve().parents[2] / 'plugins/misc/FAQManager'):
        content, filename = build_plugin_package('.')
    package = tmp_path / filename
    package.write_bytes(content)
    install_plugin(client, token, package, 'plugin:' + FAQ)
    _ready(client)
    api(client.put(BASE + DESK + '/config', json={'depot': 'Gate 17'}))
    _ready(client)
    page = {'page_id': 'manager', 'endpoint': '/entries'}
    entry = api(
        client.post(
            BASE + FAQ + '/page-api',
            json={**page, 'method': 'POST', 'body': {'question': 'Parcel collection', 'answer': 'Window 42'}},
        )
    )['entry']
    workspace = api(client.get('/api/v1/workspaces/current'))['workspace']['uuid']
    ids = {name: api(client.get(BASE + name + '/permissions'))['installation_uuid'] for name in (DESK, FAQ)}

    # Recreate the persisted result of an earlier idle sweep. Only the two
    # installations just created in this private Core may enter this state.
    database = (tmp_path / 'core/data/langbot.db').resolve(strict=True)
    assert database.is_relative_to(tmp_path.resolve())
    with closing(sqlite3.connect(f'{database.as_uri()}?mode=rw', uri=True)) as db, db:
        db.execute('PRAGMA foreign_keys = ON')
        for name, installation in ids.items():
            author, plugin = name.split('/')
            result = db.execute(
                "UPDATE plugin_settings SET tombstoned_at=CURRENT_TIMESTAMP, tombstone_reason='workspace_idle', "
                'tombstone_idle_days=3, runtime_revision=runtime_revision+1 '
                'WHERE workspace_uuid=? AND installation_uuid=? AND plugin_author=? AND plugin_name=? '
                'AND enabled=1 AND tombstoned_at IS NULL',
                (workspace, installation, author, plugin),
            )
            assert result.rowcount == 1
        db.execute(
            "INSERT INTO workspace_metadata(workspace_uuid,key,value) VALUES(?, 'plugins.idle.notice_at', "
            "strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
            (workspace,),
        )

    yield {'LANGBOT_RESTORE_DESK': ids[DESK], 'LANGBOT_RESTORE_FAQ': ids[FAQ]}

    for name, installation in ids.items():
        assert api(client.get(BASE + name + '/permissions'))['installation_uuid'] == installation
    assert api(client.get(BASE + DESK + '/config'))['config']['depot'] == 'Gate 17'
    assert api(client.post(BASE + FAQ + '/page-api', json={**page, 'method': 'GET'}))['entries'] == [entry]
    with closing(sqlite3.connect(f'{database.as_uri()}?mode=ro', uri=True)) as db:
        assert db.execute(
            'SELECT count(*) FROM plugin_settings WHERE workspace_uuid=? AND installation_uuid IN (?,?) '
            'AND tombstoned_at IS NULL AND tombstone_reason IS NULL AND tombstone_idle_days IS NULL AND enabled=1',
            (workspace, ids[DESK], ids[FAQ]),
        ).fetchone() == (2,)
        assert db.execute(
            "SELECT key FROM workspace_metadata WHERE workspace_uuid=? AND key LIKE 'plugins.idle.%' "
            "AND (key IN ('plugins.idle.notice_at', 'plugins.idle.last_restored_at') OR key LIKE 'plugins.idle.restoring.%')",
            (workspace,),
        ).fetchall() == [('plugins.idle.last_restored_at',)]
