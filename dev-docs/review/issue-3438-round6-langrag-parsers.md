# Issue 3438, Round 6A — LangRAG fallback parsing and chunking

Valid UTF-16 Markdown and HTML lost text because their parsers decoded bytes as UTF-8 and discarded decoding errors. Both now use the same BOM-aware decoder as TXT before interpreting markup. Regression cases check the extracted heading or paragraph, including Chinese and Japanese text.

The plain-text chunker could exceed the character limit when the retained overlap and the incoming piece were individually small enough but too large together. It also carried stale text across a recursively split piece, and discarded repeated whitespace separators. It now limits overlap to the space left by the incoming piece, clears buffered text before recursion, and keeps separators. Nonpositive sizes raise `ValueError`. The existing overlap clamp remains in effect for positive sizes.

## Evidence

The new tests call the installed document libraries through `FileParser.parse`. A PDF and DOCX created in memory must yield exact text. Empty, truncated and non-document inputs with those extensions must yield `None`, and the designated temporary directory must be empty after each call. Other cases cover unfinished HTML, UTF-8 BOM and UTF-16 text, GBK, Shift-JIS, embedded NUL, mixed bytes and a surrogate byte sequence. EPUB and CSV have no dedicated parser in this plugin. Empty EPUB and textual CSV exercise the fallback decoder.

Hypothesis checks signed Unicode round trips and verifies that every chunk is UTF-8 encodable, fits the character limit, and can be aligned in order to cover the entire input within the overlap allowance. With zero overlap this requires exact reconstruction, including whitespace. Three concurrent same-filename parses through one parser check isolation, including an 8,192-character single token. These tests cover ordinary malformed documents and finite generated inputs. Archive traversal, deeply nested HTML and a hard per-call termination guarantee remain unverified.

## Local verification

The checkout was at `24af163`, whose parent identifies the imported master as `5e9ecf7fd7`. Tests ran on Linux with Python 3.14, the in-tree SDK 0.7.33, Hypothesis 6.170.27 and PyPDF2 3.0.1. The missing PyPDF2 dependency was supplied from a local installation. The sandbox denied asyncio wakeup-socket writes. Both completed test runs used an external Python startup hook capping selector sleeps at 10 ms while retaining the real worker threads.

| Command | Result |
| --- | --- |
| `.venv/bin/pytest plugins/KnowledgeEngine/LangRAG/tests/ -q` | 36 passed, 1 warning, 54 subtests passed in 2.70s. PyPDF2 emitted its deprecation warning. |
| Plugin-local `python -m unittest discover -s tests -v` | 36 tests passed in 1.965s |
| `.venv/bin/ruff check` and `.venv/bin/ruff format --check` on the three changed Python files | Both passed |

The manual and shared PR workflows install Hypothesis in their LangRAG test environments. Both use unittest discovery. The local run verifies discovery with the checkout environment. The hosted Python 3.11 and released-SDK workflow was not run.
