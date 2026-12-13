"""Check the standalone Page catalogs used inside authenticated Blob iframes."""

import json
import re
from pathlib import Path


def test_memory_console_translations():
    page = Path(__file__).parents[2] / "components/pages/memory_console"
    html = (page / "index.html").read_text(encoding="utf-8")
    catalogs = {file.stem: json.loads(file.read_text(encoding="utf-8")) for file in (page / "i18n").glob("*.json")}
    marker = '<script type="application/json" id="pageMessages">'
    embedded = html.split(marker, 1)[1].split("</script>", 1)[0]
    assert json.loads(embedded) == catalogs, "Run python3 plugins/scripts/sync_page_i18n.py"
    labels = set(re.findall(r'data-(?:i18n|label)="([^"]+)"', html))
    labels.update(re.findall(r"\btext\.([a-zA-Z]+)", html.split("<script>", 1)[1]))
    for locale in ("en_US", "zh_Hans"):
        assert labels <= catalogs[locale].keys()
        assert all(value.strip() for value in catalogs[locale].values())
