"""The Page must translate even before the first successful snapshot."""

import json
import re
import unittest
from pathlib import Path


PAGES = Path(__file__).resolve().parents[1] / 'components' / 'pages'
HTML = (PAGES / 'observability.html').read_text(encoding='utf-8')
CATALOGS = {file.stem: json.loads(file.read_text(encoding='utf-8')) for file in (PAGES / 'i18n').glob('*.json')}


class PageTranslationsTests(unittest.TestCase):
    def test_blob_page_embeds_current_catalogs(self):
        marker = '<script type="application/json" id="pageMessages">'
        self.assertIn(marker, HTML)
        embedded = HTML.split(marker, 1)[1].split('</script>', 1)[0]
        self.assertEqual(json.loads(embedded), CATALOGS, 'Run python3 plugins/scripts/sync_page_i18n.py')

    def test_static_and_dynamic_labels_exist_in_both_languages(self):
        static_keys = set(re.findall(r'data-i18n="([^"]+)"', HTML))
        script = HTML.split('<script>', 1)[1].split('</script>', 1)[0]
        dynamic_keys = set(re.findall(r"'([a-z]+\.[a-zA-Z]+)'", script))
        for locale in ('en_US', 'zh_Hans'):
            with self.subTest(locale=locale):
                labels = CATALOGS[locale]
                self.assertEqual(labels.keys(), static_keys | dynamic_keys)
                self.assertTrue(all(text.strip() for text in labels.values()))
                self.assertIn('{limit}', labels['records.limit'])
