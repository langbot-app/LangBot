"""Runtime controls and bounded request telemetry for configurable mock fixtures."""

from datetime import datetime, timezone
import re
import threading
import time


DEFAULT_CONFIG = {
    'response_text': 'OK',
    'first_token_delay_ms': 25,
    'chunk_delay_ms': 10,
    'chunk_count': 0,
    'fault_status': 500,
    'fail_first_n': 0,
    'fail_every_n': 0,
    'fail_models': [],
    'fail_after_first_chunk': False,
    'fail_after_first_chunk_delay_ms': 0,
    'fail_after_first_chunk_mode': 'disconnect',
    'fail_after_first_chunk_models': [],
    'dynamic_response': True,
    'request_log_limit': 500,
}


def update_config(config, updates):
    for key, value in updates.items():
        if key not in DEFAULT_CONFIG:
            continue
        default = DEFAULT_CONFIG[key]
        if isinstance(default, bool):
            truth = str(value).lower()
            if truth in ('1', 'true', 'yes', 'on', '0', 'false', 'no', 'off'):
                config[key] = truth in ('1', 'true', 'yes', 'on')
        elif isinstance(default, int):
            if match := re.match(r'^\s*[+-]?\d+', str(value)):
                number = int(match[0])
                if 400 <= number <= 599 if key == 'fault_status' else number >= 0:
                    config[key] = number
        elif isinstance(default, list):
            values = value if isinstance(value, list) else re.split(r'[,\n]', str(value or ''))
            config[key] = [item for item in map(str.strip, map(str, values)) if item]
        elif key == 'fail_after_first_chunk_mode':
            config[key] = 'error_event' if str(value).strip().lower() == 'error_event' else 'disconnect'
        else:
            config[key] = str(value)


def time_fields(label, epoch):
    return {
        f'{label}_at': datetime.fromtimestamp(epoch, timezone.utc)
        .isoformat(timespec='milliseconds')
        .replace('+00:00', 'Z'),
        f'{label}_epoch_ms': int(epoch * 1000),
    }


def mark_timing(record, label, started):
    record.update(time_fields(label, time.time()), **{f'{label}_ms': round((time.monotonic() - started) * 1000, 3)})


class MockControl:
    def __init__(self, model, config):
        self.model = model
        self.config = DEFAULT_CONFIG | config
        self.request_count = 0
        self.recent_requests = []
        self.lock = threading.Lock()

    def snapshot(self, *, health=False, recent=False, updates=None, reset=False):
        with self.lock:
            if updates is not None:
                update_config(self.config, updates)
            if reset:
                self.request_count = 0
                self.recent_requests.clear()
            return {
                'ok': True,
                'model': self.model,
                'config': dict(self.config),
                'request_count': self.request_count,
                **({'recent_request_count': len(self.recent_requests)} if health else {}),
                **({'recent_requests': [dict(record) for record in self.recent_requests]} if recent else {}),
            }

    def begin(self, body, entry, path):
        with self.lock:
            self.request_count += 1
            number = self.request_count
            config = dict(self.config)
            model = body['model']
            should_fail = (
                number <= config['fail_first_n']
                or (config['fail_every_n'] > 0 and number % config['fail_every_n'] == 0)
                or model in config['fail_models']
            )
            record = {
                'id': f'chatcmpl-mock-{entry["request_id"]}',
                'request_number': number,
                'path': path,
                'stream': bool(body.get('stream')),
                'model': model,
                'message_count': len(body['messages']) if isinstance(body.get('messages'), list) else 0,
                'should_fail': should_fail,
                'status': 'running',
                'http_status': None,
                **time_fields('started', entry['time']),
                'at': time_fields('started', entry['time'])['started_at'],
                'content_chunk_count': 0,
                'duration_ms': None,
                **{
                    f'configured_{key}': config[key]
                    for key in ('first_token_delay_ms', 'chunk_delay_ms', 'chunk_count')
                },
            }
            for label in ('first_chunk', 'first_content_chunk', 'finished'):
                record.update({f'{label}_at': None, f'{label}_epoch_ms': None})
                if label != 'finished':
                    record[f'{label}_ms'] = None
            self.recent_requests.append(record)
            del self.recent_requests[: max(0, len(self.recent_requests) - config['request_log_limit'])]
        return config, record
