import runpy
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build-assistant-docs.py"
clean_body = runpy.run_path(str(SCRIPT))["clean_body"]


class AssistantDocsTest(unittest.TestCase):
    def test_removes_html_links_wrapping_markdown_images(self):
        body = (
            'Before\n<a href="/images/a.png" target="_blank">![A](/images/a.png)</a>\n'
            '<a href="/images/b.png">\n![B](/images/b.png)\n</a>\nAfter'
        )
        self.assertEqual(clean_body(body).split(), ["Before", "After"])

    def test_preserves_text_in_other_links(self):
        body = '<a href="/guide">Guide</a> <a href="/next">![icon](a.png)Next</a>'
        self.assertEqual(clean_body(body), '<a href="/guide">Guide</a> <a href="/next">Next</a>')
