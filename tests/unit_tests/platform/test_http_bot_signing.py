from __future__ import annotations

import time

import pytest

from langbot.pkg.platform.sources import http_bot_signing as signing

SECRET = 'test-secret'
BODY = b'{"session_id":"s","message":[]}'


@pytest.mark.parametrize(
    'timestamp',
    [
        'inf',
        '-inf',
        '+inf',
        'Infinity',
        '-Infinity',
        '1e309',
        '-1e309',
        'nan',
        '-nan',
        'NaN',
    ],
)
def test_verify_rejects_non_finite_timestamp(timestamp):
    signature = signing.compute_signature(SECRET, BODY, timestamp)
    ok, reason = signing.verify(SECRET, BODY, timestamp, signature)
    assert (ok, reason) == (False, 'bad_timestamp')


@pytest.mark.parametrize('timestamp', ['', 'not-a-number', '12.34.56', '  ', '0x10'])
def test_verify_rejects_malformed_timestamp(timestamp):
    ok, reason = signing.verify(SECRET, BODY, timestamp, 'sha256=deadbeef')
    assert (ok, reason) == (False, 'missing_headers' if not timestamp else 'bad_timestamp')


def test_verify_rejects_missing_headers():
    assert signing.verify(SECRET, BODY, None, 'sha256=deadbeef') == (False, 'missing_headers')
    assert signing.verify(SECRET, BODY, str(int(time.time())), None) == (False, 'missing_headers')


def test_verify_accepts_valid_signature():
    timestamp, signature = signing.sign(SECRET, BODY)
    assert signing.verify(SECRET, BODY, timestamp, signature) == (True, '')


def test_verify_rejects_expired_timestamp():
    timestamp, signature = signing.sign(SECRET, BODY, timestamp=int(time.time()) - 1000)
    assert signing.verify(SECRET, BODY, timestamp, signature) == (False, 'expired')


def test_verify_rejects_signature_mismatch():
    timestamp, _ = signing.sign(SECRET, BODY)
    assert signing.verify(SECRET, BODY, timestamp, 'sha256=deadbeef') == (False, 'signature_mismatch')
