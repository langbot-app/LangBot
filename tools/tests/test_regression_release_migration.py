"""Alias construction for the release-migration endpoint identity contract."""

import unittest
from urllib.parse import urlsplit

from tools.regression.regression_release_migration import _aliased_operator_dsn


class AliasedOperatorDsnTests(unittest.TestCase):
    def assert_alias(self, database_url, host, alias_host, alias_port):
        original = urlsplit(database_url)
        aliased = urlsplit(_aliased_operator_dsn(database_url, host))
        self.assertEqual(aliased.hostname, alias_host)
        self.assertEqual(aliased.port, alias_port)
        self.assertEqual(aliased.username, original.username)
        self.assertEqual(aliased.password, original.password)
        self.assertEqual(aliased.path, original.path)
        self.assertEqual(aliased.query, original.query)

    def test_ipv4_runtime_host_uses_localhost_alias(self):
        self.assert_alias(
            'postgresql://postgres:lbqa@127.0.0.1:55432/lb_release_abc',
            '127.0.0.1',
            'localhost',
            55432,
        )

    def test_localhost_runtime_host_uses_ipv4_alias(self):
        self.assert_alias(
            'postgresql://postgres:lbqa@localhost:55432/lb_release_abc',
            'localhost',
            '127.0.0.1',
            55432,
        )

    def test_casefolded_localhost_runtime_host_uses_ipv4_alias(self):
        self.assert_alias(
            'postgresql://postgres:lbqa@LOCALHOST:55432/lb_release_abc',
            'LOCALHOST',
            '127.0.0.1',
            55432,
        )

    def test_ipv6_runtime_host_keeps_port(self):
        self.assert_alias(
            'postgresql://postgres:lbqa@[::1]:55432/lb_release_abc',
            '::1',
            'localhost',
            55432,
        )

    def test_ipv6_runtime_host_without_port(self):
        self.assert_alias(
            'postgresql://postgres:lbqa@[::1]/lb_release_abc',
            '::1',
            'localhost',
            None,
        )

    def test_regular_hostname_keeps_port_and_encoded_credentials(self):
        self.assert_alias(
            'postgresql://migrator:p%40ss%2Fword@db.example.test:6432/lb_release_abc?sslmode=require',
            'db.example.test',
            'localhost',
            6432,
        )

    def test_alias_is_distinct_from_original_endpoint(self):
        database_url = 'postgresql://postgres:lbqa@127.0.0.1:55432/lb_release_abc'
        aliased = _aliased_operator_dsn(database_url, '127.0.0.1')
        self.assertNotEqual(urlsplit(database_url).hostname, urlsplit(aliased).hostname)


if __name__ == '__main__':
    unittest.main()
