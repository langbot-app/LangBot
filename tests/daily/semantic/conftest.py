"""Load both official plugins with the checkout SDK in the isolated Daily process."""

from pathlib import Path
import sys

PLUGINS = Path(__file__).resolve().parents[3] / 'plugins'
# Only LangRAG's components package is needed. Keep the project tests first.
sys.path.extend([str(PLUGINS / 'KnowledgeEngine/LangRAG'), str(PLUGINS / 'Runner/LocalAgent')])
