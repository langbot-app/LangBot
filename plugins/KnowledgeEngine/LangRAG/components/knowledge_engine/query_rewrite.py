"""Query rewriting strategies for retrieval augmentation.

Provides keyword expansion, HyDE, Multi-Query, and Step-Back rewriting to improve recall quality.
Each strategy rewrites/expands the user query before embedding and searching.
"""

import json
import logging

from langbot_plugin.api.entities.builtin.provider.message import Message
from components.observability.telemetry import add_stage_duration, hash_text, telemetry

logger = logging.getLogger(__name__)

MULTI_QUERY_COUNT = 3

KEYWORD_PROMPT = """Suggest up to six short search terms that a reference document might use
for the user's question. Prefer synonyms, formal terminology and useful alternative spellings
in the language of the question. Keep identifiers intact. Do not answer the question.
Return only a JSON array of strings, e.g. ["术语一", "术语二"]. If none are useful, return []."""

HYDE_PROMPT = """Please write a short passage that would answer the following question.
Write as if you are writing a paragraph from a reference document.
Do not say "I don't know" — just write a plausible answer.

Question: {query}

Passage:"""

MULTI_QUERY_PROMPT = """Given the following user question, generate {n} different search queries
that could help find relevant information. Each query should approach the question from a
different angle or use different terminology.

User question: {query}

Output exactly {n} queries, one per line (no numbering, no bullets):"""

STEP_BACK_PROMPT = """Given the following specific question, generate a more general/abstract
question that would help retrieve broader background context.

Specific question: {query}

General question:"""


def _extract_text(msg: Message) -> str:
    """Extract plain text from an LLM response Message."""
    if isinstance(msg.content, str):
        return msg.content.strip()
    if isinstance(msg.content, list):
        return "".join(e.text for e in msg.content if e.type == "text").strip()
    return ""


def _vector_result_sort_key(result: dict) -> tuple[int, float]:
    """Prefer lower distance; fall back to legacy score-as-distance."""
    distance = result.get("distance")
    if isinstance(distance, (int, float)):
        return (0, float(distance))

    score = result.get("score")
    if isinstance(score, (int, float)):
        return (1, float(score))

    return (2, float("inf"))


def _merge_query_results(by_id: dict[str, dict], results: list[dict], search_type) -> int:
    """Merge one query's hits and return the number of newly seen IDs."""
    previous_count = len(by_id)
    # Only pure vector distances share a scale. Auto can mix hybrid and vector hits.
    vector_only = getattr(search_type, "value", search_type) == "vector"
    for result in results:
        rid = result["id"]
        if rid not in by_id or (
            vector_only and _vector_result_sort_key(result) < _vector_result_sort_key(by_id[rid])
        ):
            by_id[rid] = result
    return len(by_id) - previous_count


def _uses_vector(search_type) -> bool:
    """Return whether this search mode needs an embedding vector."""
    return getattr(search_type, "value", search_type) != "full_text"


async def search_with_fallback(
    plugin,
    search_type,
    *,
    stage_durations: dict[str, float] | None,
    search_modes: set[str] | None,
    rewrite: bool = False,
    **kwargs,
) -> list[dict]:
    """Time each Host attempt separately. Only successful calls determine the result mode."""
    async def attempt(requested):
        mode = getattr(requested, "value", requested)
        prefix = "rewrite_" if rewrite else ""
        if mode in ("full_text", "hybrid", "vector"):
            prefix += mode + "_"
        started_at = telemetry.start_timer()
        outcome = "failed"
        try:
            results = await plugin.vector_search(search_type=requested, **kwargs)
            outcome = "search"
        finally:
            if stage_durations is not None:
                add_stage_duration(stage_durations, prefix + outcome, telemetry.elapsed_ms(started_at))
        if search_modes is not None and isinstance(mode, str):
            search_modes.add(mode)
        return results

    if getattr(search_type, "value", search_type) != "auto":
        return await attempt(search_type)
    try:
        return await attempt("hybrid")
    except Exception:
        logger.info("LangRAG auto hybrid search unavailable; falling back to vector search")
        return await attempt("vector")


def _text_log_ref(text: str | None) -> str:
    """Return a privacy-preserving text reference for logs."""
    return f"hash={hash_text(text)}, length={len(text or '')}"


async def _timed_call(stage_durations: dict[str, float] | None, stage: str, call):
    started_at = telemetry.start_timer()
    try:
        return await call()
    finally:
        if stage_durations is not None:
            add_stage_duration(stage_durations, stage, telemetry.elapsed_ms(started_at))


async def expand_query_keywords(
    plugin, model_uuid: str, query: str, stage_durations: dict[str, float]
) -> str:
    """Append bounded lexical alternatives without replacing the original question."""
    if not model_uuid:
        logger.warning("Keyword expansion has no rewrite model; searching the original query")
        return query

    try:
        response = await _timed_call(
            stage_durations,
            "rewrite_llm",
            lambda: plugin.invoke_llm(
                model_uuid,
                [Message(role="system", content=KEYWORD_PROMPT), Message(role="user", content=query)],
            ),
        )
    except Exception as exc:
        logger.warning("Keyword expansion failed (%s); searching the original query", type(exc).__name__)
        return query

    try:
        text = _extract_text(response).removeprefix("```json").removesuffix("```").strip()
        candidates = json.loads(text) if len(text) <= 2048 else None
    except (ValueError, TypeError, AttributeError):
        candidates = None

    terms: dict[str, str] = {}
    original = query.casefold()
    if isinstance(candidates, list):
        for term in candidates:
            if not isinstance(term, str):
                continue
            phrase = " ".join(term.split())
            if 0 < len(phrase) <= 64 and any(ch.isalnum() for ch in phrase) and phrase.casefold() not in original:
                terms.setdefault(phrase.casefold(), phrase)
            if len(terms) == 6:
                break
    if not terms:
        logger.info("Keyword expansion produced no usable terms; searching the original query")
        return query
    logger.info("Keyword expansion added %d terms", len(terms))
    return " ".join([query, *terms.values()])


async def retrieve_with_rewrite(
    plugin,
    query: str,
    query_rewrite: str,
    rewrite_llm: str,
    collection_id: str,
    embedding_model_uuid: str,
    fetch_k: int,
    filters,
    search_type,
    vector_weight=None,
    stage_durations: dict[str, float] | None = None,
    search_modes: set[str] | None = None,
) -> list[dict]:
    """Route to the appropriate rewrite strategy and return raw search results."""

    async def search(text, vector):
        return await search_with_fallback(
            plugin,
            search_type,
            stage_durations=stage_durations,
            search_modes=search_modes,
            rewrite=True,
            collection_id=collection_id,
            query_vector=vector,
            top_k=fetch_k,
            filters=filters,
            query_text=text,
            vector_weight=vector_weight,
        )

    if query_rewrite == "hyde":
        return await _retrieve_hyde(
            plugin,
            query,
            rewrite_llm,
            embedding_model_uuid,
            search_type,
            search,
            stage_durations,
        )
    elif query_rewrite == "multi_query":
        return await _retrieve_multi_query(
            plugin,
            query,
            rewrite_llm,
            embedding_model_uuid,
            fetch_k,
            search_type,
            search,
            stage_durations,
        )
    elif query_rewrite == "step_back":
        return await _retrieve_step_back(
            plugin,
            query,
            rewrite_llm,
            embedding_model_uuid,
            fetch_k,
            search_type,
            search,
            stage_durations,
        )
    else:
        logger.warning(
            f"Unknown query_rewrite strategy: {query_rewrite}, falling back to direct search"
        )
        query_vector: list[float] = []
        if _uses_vector(search_type):
            query_vectors = await _timed_call(
                stage_durations,
                "rewrite_embedding",
                lambda: plugin.invoke_embedding(embedding_model_uuid, [query]),
            )
            query_vector = query_vectors[0]
        return await search(query, query_vector)


async def _retrieve_hyde(
    plugin,
    query,
    rewrite_llm,
    embedding_model_uuid,
    search_type,
    search,
    stage_durations: dict[str, float] | None = None,
) -> list[dict]:
    """HyDE: generate a hypothetical document, embed it, and search with that vector."""
    logger.info(
        f"[HyDE] Generating hypothetical document "
        f"for query_ref=({_text_log_ref(query)})"
    )
    prompt = HYDE_PROMPT.format(query=query)
    resp = await _timed_call(
        stage_durations,
        "rewrite_llm",
        lambda: plugin.invoke_llm(rewrite_llm, [Message(role="user", content=prompt)]),
    )
    hypothetical_doc = _extract_text(resp) or query
    logger.info(f"[HyDE] Hypothetical document ref: {_text_log_ref(hypothetical_doc)}")

    query_vector: list[float] = []
    if _uses_vector(search_type):
        logger.info("[HyDE] Embedding hypothetical document and searching...")
        hyde_vectors = await _timed_call(
            stage_durations,
            "rewrite_embedding",
            lambda: plugin.invoke_embedding(embedding_model_uuid, [hypothetical_doc]),
        )
        query_vector = hyde_vectors[0]
    else:
        logger.info("[HyDE] Searching with hypothetical document text...")
    results = await search(hypothetical_doc, query_vector)
    logger.info(f"[HyDE] Search returned {len(results)} results")
    return results


async def _retrieve_multi_query(
    plugin,
    query,
    rewrite_llm,
    embedding_model_uuid,
    fetch_k,
    search_type,
    search,
    stage_durations: dict[str, float] | None = None,
) -> list[dict]:
    """Multi-Query: generate N query variants, search with each, merge and deduplicate."""
    logger.info(
        f"[Multi-Query] Generating {MULTI_QUERY_COUNT} sub-queries "
        f"for query_ref=({_text_log_ref(query)})"
    )
    prompt = MULTI_QUERY_PROMPT.format(query=query, n=MULTI_QUERY_COUNT)
    resp = await _timed_call(
        stage_durations,
        "rewrite_llm",
        lambda: plugin.invoke_llm(rewrite_llm, [Message(role="user", content=prompt)]),
    )
    raw_text = _extract_text(resp)
    sub_queries = [line.strip() for line in raw_text.splitlines() if line.strip()]
    sub_queries = sub_queries[:MULTI_QUERY_COUNT]
    logger.info(
        "[Multi-Query] Generated sub-query refs: "
        + ", ".join(_text_log_ref(sq) for sq in sub_queries)
    )

    # Search original query + sub-queries
    all_queries = [query] + sub_queries
    logger.info(
        f"[Multi-Query] Searching {len(all_queries)} queries "
        f"(1 original + {len(sub_queries)} generated)"
    )
    if _uses_vector(search_type):
        all_vectors = await _timed_call(
            stage_durations,
            "rewrite_embedding",
            lambda: plugin.invoke_embedding(embedding_model_uuid, all_queries),
        )
    else:
        all_vectors = [[] for _ in all_queries]

    # Search with each vector and merge results
    by_id: dict[str, dict] = {}
    for i, (search_query, vec) in enumerate(zip(all_queries, all_vectors)):
        results = await search(search_query, vec)
        new_count = _merge_query_results(by_id, results, search_type)
        logger.info(
            f"[Multi-Query] Query [{i}] returned {len(results)} results ({new_count} new)"
        )

    merged = sorted(by_id.values(), key=_vector_result_sort_key)[:fetch_k]
    logger.info(
        f"[Multi-Query] Merged: {len(by_id)} unique results, returning {len(merged)}"
    )
    return merged


async def _retrieve_step_back(
    plugin,
    query,
    rewrite_llm,
    embedding_model_uuid,
    fetch_k,
    search_type,
    search,
    stage_durations: dict[str, float] | None = None,
) -> list[dict]:
    """Step-Back: generate a broader question, search with both original and abstract queries."""
    logger.info(
        f"[Step-Back] Generating abstract question "
        f"for query_ref=({_text_log_ref(query)})"
    )
    prompt = STEP_BACK_PROMPT.format(query=query)
    resp = await _timed_call(
        stage_durations,
        "rewrite_llm",
        lambda: plugin.invoke_llm(rewrite_llm, [Message(role="user", content=prompt)]),
    )
    abstract_query = _extract_text(resp) or query
    logger.info(f"[Step-Back] Abstract query ref: {_text_log_ref(abstract_query)}")

    # Search with both original and abstract queries
    both_queries = [query, abstract_query]
    logger.info("[Step-Back] Searching original + abstract queries...")
    if _uses_vector(search_type):
        both_vectors = await _timed_call(
            stage_durations,
            "rewrite_embedding",
            lambda: plugin.invoke_embedding(
                embedding_model_uuid,
                both_queries,
            ),
        )
    else:
        both_vectors = [[] for _ in both_queries]

    # Search with both vectors and merge
    by_id: dict[str, dict] = {}
    for i, (search_query, vec) in enumerate(zip(both_queries, both_vectors)):
        label = "original" if i == 0 else "abstract"
        results = await search(search_query, vec)
        new_count = _merge_query_results(by_id, results, search_type)
        logger.info(
            f"[Step-Back] {label} query returned {len(results)} results ({new_count} new)"
        )

    merged = sorted(by_id.values(), key=_vector_result_sort_key)[:fetch_k]
    logger.info(
        f"[Step-Back] Merged: {len(by_id)} unique results, returning {len(merged)}"
    )
    return merged
