"""SR-01~03: Search MCP server (streamable HTTP, 127.0.0.1). At run start, launched after Dashboard Manager:
    python -m tools_srv.search.server --run <run_id> --port <port> --dashboard-url <DM URL> --docs <Dev. Artifacts directory>
        --index-dir runs/<run_id>/search --config-dir runs/<run_id>/mutable/search
        [--embedding-model Qwen/Qwen3-Embedding-4B] [--reranker-model Qwen/Qwen3-Reranker-0.6B] [--device cuda]
Build/load the index (SR-01), then serve. TOOL_SPECS is checked against elements.json apis.search. Implementation: index.py, config.py, service.py."""
import argparse
import logging
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # Import app.* when running with python -m.
    sys.path.insert(0, str(ROOT))

TOOL_SPECS = {
    "search": ["query", "k", "version", "rule", "component", "stage", "filters"],
    "plan_search": ["query", "k", "version", "rule", "component", "stage", "filters"],
    "fetch": ["chunk_id", "span", "version", "rule", "component", "stage"],
    "catalog": ["cursor", "limit", "version", "rule", "component", "stage"],
    "sections": ["document_id", "cursor", "limit", "version", "rule", "component", "stage"],
    "read_section": ["unit_id", "cursor", "version", "rule", "component", "stage"],
    "lookup_rules": ["control_id", "filters", "version", "rule", "component", "stage"],
    "submit_config": ["content", "reason", "source_events"],
    "versions": [],
}
HTTP_HOST = "127.0.0.1"
# GUIDE section 3 D2 (8GB GPU): Chunks have 200 words (median about 350 tokens), but tables without spaces can span thousands of tokens. Limit embedding/reranking input lengths and batch sizes.
# Store chunk text unchanged; BM25 uses all text. Without limits, one long chunk pads the entire batch to its length and exhausts GPU memory.
EMBED_MAX_TOKENS = 512
EMBED_BATCH = 8
RERANK_MAX_TOKENS = 1024
RERANK_BATCH = 4


def cap_sequence_length(embedder, max_tokens: int) -> None:
    """GUIDE section 3 D2: Load the embedder model and set the input token limit."""
    embedder.warm_up()
    model = getattr(getattr(embedder, "embedding_backend", None), "model", None)
    if model is not None:
        model.max_seq_length = int(max_tokens)


def _now() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def report_index(index, dashboard, run_id: str, clock=_now) -> None:
    """SR-01: Record skipped/unreadable files (revision 30) as evidence (component=search, stage=index, rule=null); omit the record if both lists are empty.
    versions() returns the index ID (SR-03)."""
    unreadable = list(getattr(index, "unreadable", []) or [])
    if not index.skipped and not unreadable:
        return
    dashboard.write("evidence", {"run": run_id, "rule": None, "candidate": None, "stage": "index", "component": "search",
                                 "content": {"skipped": list(index.skipped), "unreadable": unreadable, "index_id": index.index_id},
                                 "event_type": None, "ts": clock()})


def build_server(service, port: int = 8000):
    """SR-02/SR-03: Expose retrieval, paged corpus navigation, configuration submission and versions."""
    from typing import Any

    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("search", host=HTTP_HOST, port=int(port), log_level="WARNING")

    @mcp.tool(structured_output=True)
    def search(query: str, k: int | None, version: str, rule: str | None, component: str, stage: str, filters: dict | None = None) -> list[dict[str, Any]]:
        """SR-02: Hybrid search with optional document filters. Returns [{chunk_id,unit_id,document_id,text,source,location,score}]. chunk_id cites returned text; unit_id selects its source section; document_id selects a document."""
        return service.search(query, k, version, rule, component, stage, filters)

    @mcp.tool(structured_output=True)
    def plan_search(query: str, k: int | None, version: str, rule: str | None, component: str, stage: str, filters: dict | None = None) -> list[dict[str, Any]]:
        """SR-02: Fast lexical artifact navigation before planning. The Generator calls this through workflow code."""
        return service.plan_search(query, k, version, rule, component, stage, filters)

    @mcp.tool(structured_output=True)
    def catalog(cursor: int, limit: int, version: str, rule: str | None, component: str, stage: str) -> dict[str, Any]:
        """SR-02: List document metadata and navigation guides. document_id selects a document, not a text citation. Follow next_cursor until null."""
        return service.catalog(cursor, limit, version, rule, component, stage)

    @mcp.tool(structured_output=True)
    def sections(document_id: str, cursor: int, limit: int, version: str, rule: str | None, component: str, stage: str) -> dict[str, Any]:
        """SR-02: List unit_id values within a document; read_section returns their text. Follow next_cursor for the complete list."""
        return service.sections(document_id, cursor, limit, version, rule, component, stage)

    @mcp.tool(structured_output=True)
    def read_section(unit_id: str, cursor: int, version: str, rule: str | None, component: str, stage: str) -> dict[str, Any]:
        """SR-02: Read original section or rule text. Start at cursor=0; follow next_cursor until null. Cite the returned unit_id for text read."""
        return service.read_section(unit_id, cursor, version, rule, component, stage)

    @mcp.tool(structured_output=True)
    def lookup_rules(control_id: str, filters: dict | None, version: str, rule: str | None, component: str, stage: str) -> dict[str, Any]:
        """SR-02: Find prior rules by requirement/control ID. Results contain unit_id for reading text; their document_id and source rule title are navigation metadata. incomplete means absence is unproven."""
        return service.lookup_rules(control_id, filters, version, rule, component, stage)

    @mcp.tool(structured_output=True)
    def fetch(chunk_id: str, span: int, version: str, rule: str | None, component: str, stage: str) -> dict[str, Any]:
        """SR-02: Read adjacent chunks within one source unit. Returns {text,chunk_ids,truncated,included_ranges}; cite a returned chunk_id for the excerpt. Use read_section for a complete rule."""
        return service.fetch(chunk_id, span, version, rule, component, stage)

    @mcp.tool(structured_output=True)
    def submit_config(content: dict[str, Any], reason: str, source_events: list[str]) -> dict[str, Any]:
        """SR-03: Submit a new configuration version. Returns {ok, reasons, version|null}."""
        return service.submit_config(content, reason, source_events)

    @mcp.tool(structured_output=True)
    def versions() -> dict[str, Any]:
        """SR-03: {current, history, index_id}"""
        return service.versions()

    return mcp


def load_seam(spec: str):
    """TRACE-01 (GUIDE section 6 M11): Test seam loading 'module:attr'; implementation outside deployed code, enabled only by CLI argument."""
    import importlib

    module, _, attr = spec.partition(":")
    return getattr(importlib.import_module(module), attr)


def main(argv=None) -> None:
    """SR-01~03, GUIDE section 3: CLI entry: build/load the index and serve streamable-http."""
    from haystack.components.embedders import SentenceTransformersDocumentEmbedder, SentenceTransformersTextEmbedder
    from haystack.utils import ComponentDevice

    from tools_srv.dashboard_manager.client import DashboardClient
    from tools_srv.search.config import ConfigStore
    from filelock import FileLock

    from tools_srv.search.index import build_index, db_info, index_id_for, load_index, promote_matching_index, scan, write_progress
    from tools_srv.search.reranker import YesNoReranker
    from tools_srv.search.service import SearchService

    p = argparse.ArgumentParser(prog="search")
    p.add_argument("--run", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--dashboard-url", required=True)
    p.add_argument("--docs", required=True, help="Dev. Artifacts directory")
    p.add_argument("--index-dir", required=True, help="runs/<run_id>/search")
    p.add_argument("--config-dir", required=True, help="runs/<run_id>/mutable/search")
    p.add_argument("--embedding-model", default="Qwen/Qwen3-Embedding-4B")
    p.add_argument("--reranker-model", default="Qwen/Qwen3-Reranker-0.6B")
    p.add_argument("--device", default="cuda")
    p.add_argument("--load-db", default=None, help="ADM-01 (revision 31): Existing embedding DB directory; load without re-embedding")
    p.add_argument("--load-db-name", default=None, help="Embedding DB name (index ID) to load")
    p.add_argument("--cache-root", default=None, help="Shared, source-keyed embedding cache for Dev. Artifacts")
    p.add_argument("--embedder-factory", default=None, help="Test seam (TRACE-01 E2E): module:attr creating embedder/reranker; defaults to real models")
    a = p.parse_args(argv)
    if a.load_db and a.cache_root:
        p.error("--load-db and --cache-root cannot be combined")
    preloaded_index = load_index(a.load_db, a.load_db_name, a.index_dir) if a.load_db else None
    dashboard = DashboardClient(a.dashboard_url)
    try:
        if a.embedder_factory:
            print(f"TEST SEAM: embedder-factory {a.embedder_factory}", file=sys.stderr, flush=True)
            models = load_seam(a.embedder_factory)()
            doc_embedder, text_embedder, reranker, model_name = (models["document_embedder"], models["text_embedder"], models["reranker"],
                                                                 models["model_name"])
        else:
            write_progress(a.index_dir, "loading_models")  # ADM-07 (revision 31)
            device = ComponentDevice.from_str(a.device)
            # Report progress via progress.json (ADM-07), without accumulating progress bars in logs. Loading a DB does not create a document embedder.
            doc_embedder = None
            text_embedder = SentenceTransformersTextEmbedder(model=a.embedding_model, device=device, batch_size=EMBED_BATCH)
            cap_sequence_length(text_embedder, EMBED_MAX_TOKENS)
            reranker = YesNoReranker(a.reranker_model, a.device, max_length=RERANK_MAX_TOKENS, batch_size=RERANK_BATCH)
            model_name = a.embedding_model
        if a.cache_root:
            files, _ = scan(a.docs)
            identity = index_id_for([(source, digest) for source, _, digest in files], model_name)
            cache_dir = pathlib.Path(a.cache_root) / identity
            pathlib.Path(a.cache_root).mkdir(parents=True, exist_ok=True)
            with FileLock(str(cache_dir) + ".lock"):
                index = None
                if db_info(cache_dir) is None:
                    promote_matching_index(cache_dir, pathlib.Path(a.cache_root).parent, identity)
                if db_info(cache_dir) is not None:
                    try:
                        index = load_index(cache_dir, identity, a.index_dir)
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        logging.warning("Rebuilding an unreadable shared embedding cache: %s", exc)
                if index is None:
                    if doc_embedder is None:
                        doc_embedder = SentenceTransformersDocumentEmbedder(model=model_name, device=device, batch_size=EMBED_BATCH,
                                                                             progress_bar=False)
                        cap_sequence_length(doc_embedder, EMBED_MAX_TOKENS)
                    index = build_index(a.docs, cache_dir, doc_embedder, model_name, progress_dir=a.index_dir)
        else:
            if preloaded_index is not None:
                index = preloaded_index
            else:
                if doc_embedder is None:
                    doc_embedder = SentenceTransformersDocumentEmbedder(model=model_name, device=device, batch_size=EMBED_BATCH,
                                                                         progress_bar=False)
                    cap_sequence_length(doc_embedder, EMBED_MAX_TOKENS)
                index = build_index(a.docs, a.index_dir, doc_embedder, model_name)
        report_index(index, dashboard, a.run)
        service = SearchService(index, ConfigStore(a.config_dir, dashboard), text_embedder, reranker, dashboard, a.run)
        build_server(service, a.port).run(transport="streamable-http")
    finally:
        dashboard.close()


if __name__ == "__main__":
    main()
