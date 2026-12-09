"""Capture stack locations on a timed-out request in the full-stack Workflow job."""

import asyncio
import faulthandler
import os
import signal

stream = open(os.environ['LANGBOT_WORKFLOW_STACK_FILE'], 'a', buffering=1)
faulthandler.register(signal.SIGUSR1, file=stream, all_threads=True)
new_event_loop = asyncio.new_event_loop


def new_loop():
    loop = new_event_loop()

    def dump():
        print('Active asyncio task await chains', file=stream)
        for task in asyncio.all_tasks(loop):
            print('Task', id(task), file=stream)
            coro = task.get_coro()
            while coro is not None:
                frame = getattr(coro, 'cr_frame', None) or getattr(coro, 'gi_frame', None)
                if frame is not None:
                    print(frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name, file=stream)
                coro = getattr(coro, 'cr_await', None) or getattr(coro, 'gi_yieldfrom', None)

    loop.add_signal_handler(signal.SIGUSR2, dump)
    return loop


asyncio.new_event_loop = new_loop
