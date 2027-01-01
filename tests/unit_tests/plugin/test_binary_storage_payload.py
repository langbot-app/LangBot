"""A failed plugin write must not replace the last successfully stored bytes."""

import base64
from types import SimpleNamespace

import pytest

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from tests.unit_tests.plugin.test_handler_actions import make_handler


@pytest.mark.asyncio
@pytest.mark.usefixtures('installed_legacy_plugin')
@pytest.mark.parametrize('invalid', ['????', 'YQ==Yg==', 'YQ'])
async def test_invalid_binary_value_keeps_the_previous_value(plugin_db, invalid):
    await plugin_db.commit()
    app = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    app.persistence_mgr = PersistenceManager(app, mode=PersistenceMode.CLOUD_RUNTIME)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: plugin_db.bind)
    actions = make_handler(app).actions
    record = {'owner_type': 'plugin', 'key': 'document'}
    previous = base64.b64encode(b'original').decode()
    write = actions['set_binary_storage']
    assert (await write({**record, 'value_base64': previous})).code == 0

    response = await write({**record, 'value_base64': invalid})
    saved = await actions['get_binary_storage'](record)
    assert saved.code == 0 and saved.data['value_base64'] == previous
    assert response.code != 0

    assert (await write({**record, 'value_base64': ''})).code == 0
    assert (await actions['get_binary_storage'](record)).data == {'value_base64': ''}
