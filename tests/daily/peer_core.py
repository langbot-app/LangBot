"""Run Core with an in-memory external peer inside the isolated Daily process."""

from pathlib import Path
import runpy
import sys


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    peer = sys.argv.pop(1)
    if peer == 'catalog':
        from tests.daily.catalog_peer import install
    elif peer == 'devices':
        from tests.daily.device_peer import install
    elif peer == 'commands':
        from tests.daily.commands_peer import install
    elif peer == 'connected':
        from tests.daily.mcp_peer import install
    else:
        raise ValueError('Unknown local browser peer')
    install()
    runpy.run_module('langbot', run_name='__main__', alter_sys=True)
