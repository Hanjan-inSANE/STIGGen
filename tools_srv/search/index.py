"""SR-01: Catalog original artifact units before Haystack cleaning, splitting and embedding.
Retain complete source units beside retrieval chunks; report unreadable and unsupported files explicitly.
Persist both corpus and embedding store under the selected index directory."""
import hashlib
import html.parser
import json
import logging
import os
import pathlib
import shutil
import uuid
from tools_srv.search.corpus import CORPUS_REVISION, SUPPORTED, build_catalog

from haystack import Document, component

SUPPORTED_SUFFIXES = tuple(sorted(SUPPORTED))
SPLIT_LENGTH_WORDS = 200  # GUIDE §3 D2
SPLIT_OVERLAP_WORDS = 40  # GUIDE §3 D2
STORE_FILE = "store.json"
INDEX_FILE = "index.json"
PROGRESS_FILE = "progress.json"  # ADM-07 (revision 31): Admin reads indexing progress for the run startup UI.
EMBED_SLICE = 128  # ADM-07: Embed in batches of this size and update progress without changing results.


def write_progress(index_dir, phase: str, done=None, total=None, item=None) -> None:
    """ADM-07/SR-01 (revision 31): Write {phase, done, total, item} to index_dir/progress.json via temporary-file replacement. Write failure does not stop indexing."""
    d = pathlib.Path(index_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (PROGRESS_FILE + ".tmp")
        tmp.write_text(json.dumps({"phase": phase, "done": done, "total": total, "item": item}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / PROGRESS_FILE)
    except OSError:
        pass


def chunk_id_for(source: str, chunk_index: int) -> str:
    """SR-01: chunk_id = first eight characters of sha1(source) + ':' + chunk_index."""
    return hashlib.sha1(source.encode("utf-8")).hexdigest()[:8] + ":" + str(chunk_index)


def index_id_for(files: list, model_name: str) -> str:
    """SR-01: Hash source contents, embedding model and parser revision into the index identity."""
    listing = json.dumps(sorted([list(f) for f in files]), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((listing + model_name + str(CORPUS_REVISION)).encode("utf-8")).hexdigest()[:16]


class _TextOnly(html.parser.HTMLParser):
    """SR-01 HTML: Strip tags and retain body text, excluding script/style; block boundaries become newlines."""

    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "section", "article", "table", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


@component
class HtmlToDocument:
    """SR-01: .html -> Document using standard-library html.parser, without an external extractor."""

    @component.output_types(documents=list[Document])
    def run(self, sources: list):
        """SR-01: File path list -> body-text Document list."""
        docs = []
        for s in sources:
            p = _TextOnly()
            p.feed(pathlib.Path(s).read_text(encoding="utf-8", errors="replace"))
            docs.append(Document(content="".join(p.parts), meta={"file_path": str(s)}))
        return {"documents": docs}


def _converter(suffix: str):
    from haystack.components.converters import PyPDFToDocument, TextFileToDocument

    if suffix == ".pdf":
        return PyPDFToDocument()
    if suffix in (".md", ".txt"):
        return TextFileToDocument()
    if suffix == ".html":
        return HtmlToDocument()
    raise ValueError(suffix)


def scan(docs_dir) -> tuple:
    """SR-01: Files beneath Dev. Artifacts root -> supported [(source, path, sha256)] and skipped [source]. source is a root-relative path with / separators."""
    root = pathlib.Path(docs_dir)
    files, skipped = [], []
    for p in sorted(x for x in root.rglob("*") if x.is_file()):
        source = p.relative_to(root).as_posix()
        if p.suffix.lower() in SUPPORTED_SUFFIXES:
            files.append((source, p, hashlib.sha256(p.read_bytes()).hexdigest()))
        else:
            skipped.append(source)
    return files, skipped


def split_file(source: str, path: pathlib.Path, units=None) -> list:
    """SR-01: One file -> chunk Documents. id = chunk_id; meta = {source, chunk_index, page (PDF only, otherwise null), split_idx_start}."""
    from haystack.components.preprocessors import DocumentCleaner, DocumentSplitter

    suffix = path.suffix.lower()
    docs = ([Document(content=u.get("index_text", u["text"]), meta={"unit_id": u["unit_id"], "kind": u["kind"],
                                               "document_id": u["document_id"], "title": u["title"],
                                               "source_page": u["location"].get("page")}) for u in units]
            if units is not None else _converter(suffix).run(sources=[path])["documents"])
    docs = DocumentCleaner().run(documents=[d for d in docs if d.content])["documents"]
    splitter = DocumentSplitter(split_by="word", split_length=SPLIT_LENGTH_WORDS, split_overlap=SPLIT_OVERLAP_WORDS)
    if hasattr(splitter, "warm_up"):
        splitter.warm_up()
    chunks = splitter.run(documents=docs)["documents"] if docs else []
    out = []
    for i, c in enumerate(chunks):
        out.append(Document(id=chunk_id_for(source, i), content=c.content, meta={
            **{k: c.meta[k] for k in ("unit_id", "kind", "document_id", "title") if k in c.meta},
            "source": source, "chunk_index": i,
            "page": c.meta.get("source_page", c.meta.get("page_number")) if suffix == ".pdf" else None,
            "split_idx_start": c.meta.get("split_idx_start"),
        }))
    return out


class SearchIndex:
    """SR-01: One index: InMemoryDocumentStore, index_id, skipped/unreadable files (revision 30), chunk_id-to-chunk map, and source-to-ordered-chunks map."""

    def __init__(self, store, index_id: str, skipped: list, sources: list, unreadable: list | None = None, catalog=None):
        self.store = store
        self.index_id = index_id
        self.skipped = list(skipped)
        self.unreadable = list(unreadable or [])
        self.sources = list(sources)
        self.catalog = catalog or {"revision": CORPUS_REVISION, "documents": [], "units": {}}
        docs = store.filter_documents()
        for doc in docs:
            unit = self.catalog["units"].get(doc.meta.get("unit_id"))
            if unit is None or unit["source"] != doc.meta.get("source") or unit["document_id"] != doc.meta.get("document_id"):
                raise ValueError("embedding store contains chunks without matching source units; rebuild it from the source artifacts")
        self.by_id = {d.id: d for d in docs}
        self.by_source: dict = {}
        for d in docs:
            self.by_source.setdefault(d.meta["source"], []).append(d)
        for lst in self.by_source.values():
            lst.sort(key=lambda d: d.meta["chunk_index"])


def _read_catalog(db_dir) -> dict | None:
    """Return a compatible source catalog only when the persisted index is complete."""
    try:
        catalog = json.loads((pathlib.Path(db_dir) / "corpus.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(catalog, dict) or catalog.get("revision") != CORPUS_REVISION
            or not isinstance(catalog.get("documents"), list) or not isinstance(catalog.get("units"), dict)):
        return None
    return catalog


def _catalog_matches_metadata(meta: dict, catalog: dict) -> bool:
    """Check the source identity and links required by search before accepting a saved index."""
    try:
        files = meta["files"]
        model = meta["model"]
        documents = catalog["documents"]
        units = catalog["units"]
        if (not isinstance(files, list) or not isinstance(model, str) or not model
                or not isinstance(meta["chunks"], int) or meta["chunks"] < 0
                or index_id_for(files, model) != meta["index_id"]):
            return False
        expected = sorted((source, digest) for source, digest in files)
        actual = sorted((doc["source"], doc["sha256"]) for doc in documents)
        if expected != actual or len({doc["document_id"] for doc in documents}) != len(documents):
            return False
        sources = {doc["document_id"]: doc["source"] for doc in documents}
        return all(uid == unit["unit_id"] and unit["source"] == sources[unit["document_id"]]
                   and isinstance(unit["text"], str) for uid, unit in units.items())
    except (KeyError, TypeError, ValueError):
        return False


def db_info(db_dir) -> dict | None:
    """SR-01/ADM-01 (revision 31): Embedding DB (index directory) metadata {name (=index ID), path, built_at, model, documents, chunks}. Return None
    unless the complete, compatible index and source catalog are present. For older indexes without built_at, use store.json modification time."""
    import datetime

    d = pathlib.Path(db_dir)
    meta_path, store_path = d / INDEX_FILE, d / STORE_FILE
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    catalog = _read_catalog(d)
    if (not isinstance(meta, dict) or not store_path.is_file() or catalog is None
            or not _catalog_matches_metadata(meta, catalog)):
        return None
    built = meta.get("built_at") or datetime.datetime.fromtimestamp(store_path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    return {"name": meta["index_id"], "path": str(d.resolve()), "built_at": built, "model": meta.get("model"),
            "documents": len(meta.get("files") or []), "chunks": meta.get("chunks")}


def load_index(db_dir, name: str, progress_dir=None) -> SearchIndex:
    """SR-01/ADM-01 (revision 31): Load an existing embedding DB without re-embedding. Raise ValueError if its index ID differs or no complete index exists."""
    from haystack.document_stores.in_memory import InMemoryDocumentStore

    d = pathlib.Path(db_dir)
    catalog = _read_catalog(d)
    if (d / INDEX_FILE).is_file() and (d / STORE_FILE).is_file() and catalog is None:
        raise ValueError("embedding index has no compatible document catalog; rebuild it from the source artifacts")
    info = db_info(db_dir)
    if info is None:
        raise ValueError(f"no embedding DB in {db_dir}")
    if info["name"] != name:
        raise ValueError(f"embedding DB name does not match: {info['name']} in {db_dir}")
    if progress_dir is not None:
        write_progress(progress_dir, "loading_index")
    meta = json.loads((d / INDEX_FILE).read_text(encoding="utf-8"))
    try:
        store = InMemoryDocumentStore.load_from_disk(str(d / STORE_FILE))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("embedding store is unreadable; rebuild it from the source artifacts") from exc
    if len(store.filter_documents()) != meta["chunks"]:
        raise ValueError("embedding store chunk count does not match index metadata; rebuild it from the source artifacts")
    result = SearchIndex(store, meta["index_id"], meta.get("skipped") or [], [s for s, _ in meta["files"]], meta.get("unreadable"),
                         catalog)
    if progress_dir is not None:
        write_progress(progress_dir, "ready", meta.get("chunks"), meta.get("chunks"))
    return result


def promote_matching_index(cache_dir, runs_root, index_id: str) -> bool:
    """Copy a compatible per-run index into the shared cache without re-embedding."""
    cache_dir = pathlib.Path(cache_dir)
    root = pathlib.Path(runs_root)
    if not root.is_dir():
        return False
    for run_dir in root.iterdir():
        if not run_dir.is_dir() or not run_dir.name.startswith("RUN"):
            continue
        source = run_dir / "search"
        try:
            meta = json.loads((source / INDEX_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or meta.get("index_id") != index_id or db_info(source) is None:
            continue
        cache_dir.mkdir(parents=True, exist_ok=True)
        for filename in (STORE_FILE, "corpus.json", INDEX_FILE):
            temporary = cache_dir / f"{filename}.{uuid.uuid4().hex}.tmp"
            try:
                shutil.copyfile(source / filename, temporary)
                os.replace(temporary, cache_dir / filename)
            finally:
                temporary.unlink(missing_ok=True)
        return True
    return False


def build_index(docs_dir, index_dir, doc_embedder, model_name: str, progress_dir=None) -> SearchIndex:
    """SR-01: Build an index if absent or documents/model changed, otherwise load runs/<run_id>/search/ (ADM-09 resume). File contents and model name determine the index ID."""
    from haystack.document_stores.in_memory import InMemoryDocumentStore

    index_dir = pathlib.Path(index_dir)
    progress_dir = pathlib.Path(progress_dir) if progress_dir is not None else index_dir
    files, skipped = scan(docs_dir)
    index_id = index_id_for([(s, h) for s, _, h in files], model_name)
    meta_path, store_path = index_dir / INDEX_FILE, index_dir / STORE_FILE
    if meta_path.is_file() and store_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        catalog = _read_catalog(index_dir)
        if (isinstance(meta, dict) and meta.get("index_id") == index_id and catalog is not None
                and _catalog_matches_metadata(meta, catalog)):
            try:
                write_progress(progress_dir, "loading_index")
                store = InMemoryDocumentStore.load_from_disk(str(store_path))
                if len(store.filter_documents()) != meta["chunks"]:
                    raise ValueError("embedding store chunk count does not match index metadata")
                result = SearchIndex(store, index_id, skipped, [s for s, _, _ in files], meta.get("unreadable"), catalog)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                logging.warning("Rebuilding an unreadable embedding cache from source artifacts: %s", exc)
            else:
                write_progress(progress_dir, "ready", meta["chunks"], meta["chunks"])
                return result
    catalog = build_catalog(files)
    chunks, unreadable = [], []
    write_progress(progress_dir, "reading", 0, len(files))
    for i, (source, path, _) in enumerate(files):  # SR-01 (revision 30): Record supported but unreadable/empty files separately; converters only warn and skip them.
        try:
            source_units = [u for u in catalog["units"].values() if u["source"] == source]
            got = split_file(source, path, source_units)
        except Exception as exc:  # noqa: BLE001 — Record individual conversion failures without stopping the entire index.
            unreadable.append({"source": source, "reason": f"{type(exc).__name__}: {exc}"})
            got = []
        else:
            if not got:
                unreadable.append({"source": source, "reason": "no text extracted"})
        chunks += got
        write_progress(progress_dir, "reading", i + 1, len(files), source)
    if chunks:
        if hasattr(doc_embedder, "warm_up"):
            doc_embedder.warm_up()
        embedded = []
        write_progress(progress_dir, "embedding", 0, len(chunks))
        for start in range(0, len(chunks), EMBED_SLICE):
            embedded += doc_embedder.run(documents=chunks[start:start + EMBED_SLICE])["documents"]
            write_progress(progress_dir, "embedding", len(embedded), len(chunks))
        chunks = embedded
    write_progress(progress_dir, "saving", len(chunks), len(chunks))
    store = InMemoryDocumentStore(embedding_similarity_function="cosine")
    store.write_documents(chunks)
    index_dir.mkdir(parents=True, exist_ok=True)
    store.save_to_disk(str(store_path))
    (index_dir / "corpus.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    import datetime

    meta_path.write_text(json.dumps({"index_id": index_id, "model": model_name, "files": [[s, h] for s, _, h in files],
                                     "skipped": skipped, "unreadable": unreadable, "chunks": len(chunks),
                                     "built_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")},  # ADM-07 (revision 31): Creation date shown in the GUI.
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    write_progress(progress_dir, "ready", len(chunks), len(chunks))
    return SearchIndex(store, index_id, skipped, [s for s, _, _ in files], unreadable, catalog)
