from __future__ import annotations

import logging

from langbot.pkg.core.startup_timing import StartupTimer


def test_phases_before_logger_are_flushed_and_finish_logs_once(caplog):
    timer = StartupTimer()
    timer.record('LoadConfigStage', 0.25)
    timer.lap('early')
    logger = logging.getLogger('startup-timing-test')
    with caplog.at_level(logging.INFO, logger='startup-timing-test'):
        timer.attach_logger(logger)
        timer.lap('persistence')
        timer.finish('plugin_runtime_ready')
        timer.finish('plugin_runtime_ready')
        timer.milestone('after_finish')

    messages = [record.getMessage() for record in caplog.records]
    assert messages[0].startswith('Startup phase LoadConfigStage took 0.25s')
    assert messages[1].startswith('Startup phase early took')
    assert messages[2].startswith('Startup phase persistence took')
    assert [m for m in messages if 'plugin_runtime_ready' in m] == [messages[3]]
    assert not any('after_finish' in m for m in messages)
