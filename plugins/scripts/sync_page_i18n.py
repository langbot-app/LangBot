"""Embed plugin-local catalogs for Pages served via opaque blob URLs."""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = (
    ROOT / "KnowledgeEngine/LongTermMemory/components/pages/memory_console/index.html",
    ROOT / "misc/GeneralParsers/components/pages/observability.html",
)


def sync(page: Path, check: bool) -> bool:
    html = page.read_text(encoding="utf-8")
    before, marker, rest = html.partition('<script type="application/json" id="pageMessages">')
    _, end, after = rest.partition("</script>")
    if not marker or not end:
        raise ValueError(f"Missing pageMessages block in {page}")
    catalogs = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((page.parent / "i18n").glob("*.json"))
    }
    if "en_US" not in catalogs or any(catalog.keys() != catalogs["en_US"].keys() for catalog in catalogs.values()):
        raise ValueError(f"Missing or inconsistent Page translations in {page.parent}")
    encoded = json.dumps(catalogs, ensure_ascii=False, indent=2).replace("<", r"\u003c")
    updated = f"{before}{marker}\n{encoded}\n{end}{after}"
    if html == updated:
        return True
    print(page.relative_to(ROOT))
    if not check:
        page.write_text(updated, encoding="utf-8")
    return not check


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail on stale embedded catalogs")
    args = parser.parse_args()
    results = [sync(page, args.check) for page in PAGES]
    raise SystemExit(0 if all(results) else 1)
