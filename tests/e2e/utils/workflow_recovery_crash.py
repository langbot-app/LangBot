"""Start a real Core and simulate process loss at a single file delivery boundary."""

import asyncio
import os
from pathlib import Path
import sys

from langbot.__main__ import main


def install_cutpoint(position):
    if position == 'accepted':
        from langbot.pkg.agent.runner.handoff import EventHandoff

        submit = EventHandoff.submit

        async def lose_acceptance(self, caller, request_id, *args, **kwargs):
            result = await submit(self, caller, request_id, *args, **kwargs)
            if kwargs.get('source') != 'workflow':
                return result
            # The request committed but its caller has not received a response.
            async with asyncio.timeout(40):
                while True:
                    receipt = await self.receipt(caller, request_id)
                    if receipt['status'] == 'completed':
                        assert len(receipt['output_artifact_ids']) == 1
                        os._exit(76)
                    assert receipt['status'] in ('queued', 'claimed', 'running')
                    await asyncio.sleep(0.1)

        EventHandoff.submit = lose_acceptance
    elif position in ('before', 'revoked'):
        from langbot.pkg.workflow import delegation

        async def stop_before_delivery(*args, **kwargs):
            # The child has finished. The Host has not attempted to send anything.
            if position == 'revoked':
                Path('revoke').touch()
                async with asyncio.timeout(20):
                    while not Path('revoked').is_file():
                        await asyncio.sleep(0.05)
            os._exit(74)

        delegation.deliver_files = stop_before_delivery
    elif position == 'after':
        from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter

        reply = LarkAdapter.reply_message

        async def stop_after_delivery(self, *args, **kwargs):
            await reply(self, *args, **kwargs)
            # The peer has accepted the file. The caller cannot tell whether it arrived.
            os._exit(75)

        LarkAdapter.reply_message = stop_after_delivery
    else:
        raise ValueError('Unknown crash boundary')


if __name__ == '__main__':
    install_cutpoint(sys.argv.pop())
    main()
