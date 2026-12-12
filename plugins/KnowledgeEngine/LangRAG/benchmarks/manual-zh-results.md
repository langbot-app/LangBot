# Chinese manual retrieval comparison · 2026-12-12

Keep full-text search as the low-resource default. On this public support-manual sample, LLM keyword expansion recovered one more complete, cited answer. Hybrid search with a Chinese embedding model recovered both answers missed by plain full-text. One additional correct answer changes the score by 9.1 percentage points, so this set is too small to select a tokenizer or reranker.

| Retrieval mode | Document recall@3 | MRR@3 | All answer facts correct | All facts supported by cited chunks |
| --- | ---: | ---: | ---: | ---: |
| Full-text | 81.8% | 0.818 | 9/11 | 9/11 |
| Full-text + LLM keyword expansion | 90.9% | 0.909 | 10/11 | 10/11 |
| Hybrid + BAAI/bge-small-zh-v1.5 | 100% | 0.818 | 11/11 | 11/11 |

Each arm also abstained without a citation on one unanswerable question. The retriever returned up to five chunks; recall@3 uses the first three distinct source documents in those results. All returned chunks were available for answering. Lower MRR for hybrid than for expanded text means the first relevant source did not always have the best rank, even when the required passages reached the answer model.

**Where the modes differed.** Searching with the colloquial question about a slow Pod missed the startup-probe budget and setting. The LLM supplied terms including `启动探针` and `failureThreshold`; the expanded search found the manual’s 30-minute budget. Both text modes missed the command table for “忘掉刚才那一问一答 / 重新说一遍”; the Chinese hybrid arm retrieved the table with `/undo` and `/retry`. Known product terms supplied by the LLM can contribute to the gain independently of Chinese segmentation.

**Model sensitivity.** The same comparison with Chroma’s real English all-MiniLM-L6-v2 ONNX encoder gave 81.8% recall@3 and 7/11 supported answers in its hybrid arm. Its tokenizer mapped 224 of the questions’ 356 non-padding wordpieces to `[UNK]`. This run uses a different real model and serves as a sensitivity check.

**Run and scoring.** Two isolated LangBot Core, Plugin Runtime, LangRAG, SQLite FTS5 and Chroma runs ingested 12 unmodified Chinese MDX pages from this repository. The 12 fixed questions cover five terminology, five colloquial, one two-source and one unanswerable case. Both runs used LangRAG’s chunk settings 420/60 and top-5 retrieval. An isolated, tool-free `gpt-6.2-sol` session behind a loopback OpenAI-compatible test adapter supplied real keyword expansions and evidence-only answers. The model received no gold labels. Each run recorded 12 successful rewrite calls and 12 accepted expansions in the plugin logs, with zero fallbacks. Identical answer prompts could reuse an earlier real generation; the BGE run reused 17 exact prompts from the MiniLM run. Providers and CPU test adapters differ from production; this comparison does not measure production latency or cost.

The Chinese encoder used FP32 ONNX, CLS pooling, L2 normalization and no query prefix. The BAAI publisher weights at `02ed473a` and the Xenova export at `313386ad` matched on all 69 encoder parameter tensors after layout conversion. The integration ran on base `43508cf267dd` with the P1 candidate. The installed LangRAG implementation and rewrite source SHA-256 prefixes were `aad608d966dc` and `09acb8d5fe4b`. Both runs used generation dataset SHA-256 `140897d7bb67bb2674aa33917224c419c2a435a5fd707a9cb63bcdd2245275d3`. Independent review of the saved answers identified an equivalent citation for the command facts in the manual’s table. All six arms were rescored against `024e8a6bdfff68de103d5eb5cec789095d8c0e864f1e898183743525499a0823` with the same saved predictions and ranks. This credited the cited table in both hybrid arms.

See the [benchmark commands and metric definitions](README.md#compare-live-full-text-expanded-and-hybrid-retrieval) and [fixed questions and evidence rubric](datasets/langbot_manual_zh.json).
