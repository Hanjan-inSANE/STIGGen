"""SR-02, SR-03: Search/fetch. Search applies pinned configuration to a Haystack pipeline (BM25 + embedding retrieval -> DocumentJoiner RRF, GUIDE section 3 D2):
exclude_sources -> retriever filters (resolve source globs to excluded source lists); default_k -> top_k; source_weights -> first matching glob's factor on the merged score;
rerank -> reranker scores before final selection. Fetch concatenates same-unit chunks at chunk_index +/-span in order, removing overlap.
Search itself writes evidence for every call (component=search, stage=supplied stage)."""
import dataclasses
import datetime
import fnmatch

from tools_srv.errors import InvalidArgument
from tools_srv.search.config import DEFAULT_K

SPAN_MAX = 3  # SR-02


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def weight_for(source: str, weights: dict) -> float:
    """SR-03: Weight of the first source-matching glob, otherwise 1."""
    for glob, w in (weights or {}).items():
        if fnmatch.fnmatchcase(source, glob):
            return float(w)
    return 1.0


def excluded(sources, patterns) -> list:
    """SR-03: Sources matching exclude_sources globs."""
    return [s for s in sources if any(fnmatch.fnmatchcase(s, g) for g in patterns or [])]


class SearchService:
    """SR-02/SR-03: index (SearchIndex), configs (ConfigStore), Haystack text_embedder/reranker, dashboard (DM client), run_id."""

    def __init__(self, index, configs, text_embedder, reranker, dashboard, run_id: str, clock=_now):
        self.index = index
        self.configs = configs
        self.text_embedder = text_embedder
        self.reranker = reranker
        self.dashboard = dashboard
        self.run_id = run_id
        self.clock = clock
        self._pipeline = None
        self._bm25 = None

    def versions(self) -> dict:
        """SR-03 (revision 23): {current, history, index_id, current_config}: configuration versions, this run's index ID (SR-01), and current configuration for HM-04 cards."""
        v = self.configs.versions()
        return dict(v, index_id=self.index.index_id, current_config=self.configs.load(v["current"]))

    def submit_config(self, content, reason, source_events):
        """SR-03: Validate agent annotations against this corpus before publishing a configuration version."""
        from tools_srv.search.guides import validate_guides
        errors = validate_guides(content.get("document_guides", []), self.index.catalog) if isinstance(content, dict) else []
        if errors:
            return {"ok": False, "reasons": errors, "version": None}
        return self.configs.submit_config(content, reason, source_events)

    def _query_pipeline(self):
        """GUIDE §3 D2: text_embedder → InMemoryEmbeddingRetriever, InMemoryBM25Retriever → DocumentJoiner(reciprocal_rank_fusion)."""
        if self._pipeline is None:
            from haystack import Pipeline
            from haystack.components.joiners import DocumentJoiner
            from haystack.components.retrievers.in_memory import InMemoryBM25Retriever, InMemoryEmbeddingRetriever

            p = Pipeline()
            p.add_component("text_embedder", self.text_embedder)
            p.add_component("embedding_retriever", InMemoryEmbeddingRetriever(self.index.store))
            p.add_component("bm25_retriever", InMemoryBM25Retriever(self.index.store))
            p.add_component("joiner", DocumentJoiner(join_mode="reciprocal_rank_fusion"))
            p.connect("text_embedder.embedding", "embedding_retriever.query_embedding")
            p.connect("bm25_retriever", "joiner")
            p.connect("embedding_retriever", "joiner")
            self._pipeline = p
        return self._pipeline

    def _lexical_retriever(self):
        """Reuse one index-backed retriever for inexpensive planning navigation."""
        if self._bm25 is None:
            from haystack.components.retrievers.in_memory import InMemoryBM25Retriever
            self._bm25 = InMemoryBM25Retriever(self.index.store)
        return self._bm25

    def _record(self, rule, stage, content) -> None:
        """SR-02: Evidence record (component=search, stage=supplied stage, rule|null). Callers must not duplicate it."""
        self.dashboard.write("evidence", {"run": self.run_id, "rule": rule, "candidate": None, "stage": stage, "component": "search",
                                          "content": content, "event_type": None, "ts": self.clock()})

    def _documents(self, cfg):
        """SR-02/03: Combine extracted facts with explicitly labeled, source-linked navigation guides."""
        guides = {g["document_id"]: g for g in cfg.get("document_guides", [])}
        return [dict(d, guide=guides.get(d["document_id"], {})) for d in self.index.catalog["documents"]]

    def _selected(self, cfg, filters):
        """SR-02: Apply explicit document filters before either retrieval engine runs."""
        filters = {} if filters is None else filters
        allowed = {"document_id", "source", "document_type", "product", "product_version"}
        if not isinstance(filters, dict) or set(filters) - allowed:
            raise InvalidArgument("unknown document filter")
        if any(not isinstance(v, str) for v in filters.values()):
            raise InvalidArgument("document filter values must be strings")
        docs = []
        for doc in self._documents(cfg):
            values = dict(doc, **{k: v for k, v in doc["guide"].items() if k in allowed})
            if not excluded([doc["source"]], cfg.get("exclude_sources")) and all(values.get(k) == v for k, v in filters.items()):
                docs.append(doc)
        return docs

    def catalog(self, cursor, limit, version, rule, component, stage):
        """SR-02: Page through the entire corpus inventory; sections are read on demand."""
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0 or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise InvalidArgument("cursor must be nonnegative and limit must be 1..100")
        docs = self._documents(self.configs.load(version))
        page = docs[cursor:cursor + limit]
        descriptions = []
        for document in page:
            entry = {k: v for k, v in document.items() if k not in ("sections", "members", "guide")}
            entry["section_count"] = len(document["sections"])
            entry["guide"] = {k: v for k, v in document["guide"].items() if k != "rules"}
            entry["guide"]["indexed_rule_count"] = len(document["guide"].get("rules", []))
            if "members" in document:
                from collections import Counter
                entry["archive_member_statuses"] = dict(Counter(m["status"] for m in document["members"]))
            descriptions.append(entry)
        result = {"documents": descriptions,
                  "total": len(docs), "next_cursor": cursor + limit if cursor + limit < max(len(docs), len(self.index.skipped)) else None,
                  "skipped": self.index.skipped[cursor:cursor + limit], "skipped_total": len(self.index.skipped)}
        self._record(rule, stage, {"call": "catalog", "caller": component, "version": version,
                                   "cursor": cursor, "next_cursor": result["next_cursor"], "document_ids": [d["document_id"] for d in page]})
        return result

    def sections(self, document_id, cursor, limit, version, rule, component, stage):
        """SR-02: List actual section/rule boundaries of one document without reading all content."""
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0 or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise InvalidArgument("invalid section pagination")
        docs = {d["document_id"]: d for d in self._documents(self.configs.load(version))}
        if document_id not in docs:
            raise InvalidArgument("unknown document_id")
        items = docs[document_id]["sections"]
        result = {"document_id": document_id, "sections": items[cursor:cursor + limit],
                  "next_cursor": cursor + limit if cursor + limit < len(items) else None}
        self._record(rule, stage, {"call": "sections", "caller": component, "version": version,
                                   "document_id": document_id,
                                   "results": [{"unit_id": item["unit_id"]} for item in result["sections"]]})
        return result

    def _units(self, cfg):
        """SR-02/03: Materialize source-validated rule spans supplied by the corpus-reading agent."""
        units = dict(self.index.catalog["units"])
        for guide in cfg.get("document_guides", []):
            for i, link in enumerate(guide.get("rules", [])):
                from tools_srv.search.guides import resolve_span
                text = "\n".join(units[p["unit_id"]]["text"][slice(*resolve_span(p, units[p["unit_id"]]["text"]))] for p in link["parts"])
                uid = f"{guide['document_id']}:r{i}"
                units[uid] = {"unit_id": uid, "document_id": guide["document_id"], "kind": "rule",
                              "title": link["rule_id"], "text": text, "references": link["control_ids"],
                              "location": {"parts": link["parts"]}, "source": self.index.catalog["units"][link["parts"][0]["unit_id"]]["source"]}
        return units

    def read_section(self, unit_id, cursor, version, rule, component, stage):
        """Read the complete remaining original source unit."""
        units = self._units(self.configs.load(version))
        if unit_id not in units or not isinstance(cursor, int) or isinstance(cursor, bool) or not 0 <= cursor <= len(units[unit_id]["text"]):
            raise InvalidArgument("unknown unit_id or invalid cursor")
        unit = units[unit_id]
        end = len(unit["text"])
        result = {k: unit[k] for k in ("unit_id", "document_id", "source", "kind", "title", "location")}
        result.update(text=unit["text"][cursor:end], start=cursor, end=end, total_chars=len(unit["text"]),
                      next_cursor=end if end < len(unit["text"]) else None, complete=cursor == 0 and end == len(unit["text"]))
        self._record(rule, stage, {"call": "read_section", "caller": component, "version": version,
                                   "unit_id": unit_id, "start": cursor, "end": end,
                                   "total_chars": len(unit["text"]), "next_cursor": result["next_cursor"],
                                   "results": [{"unit_id": unit_id, "source": unit["source"]}]})
        return result

    def lookup_rules(self, control_id, filters, version, rule, component, stage):
        """SR-02: Exact identifier lookup, with explicit incomplete-corpus status rather than false absence."""
        if not isinstance(control_id, str) or not control_id.strip():
            raise InvalidArgument("control_id must be a nonempty string")
        cfg = self.configs.load(version)
        docs = self._selected(cfg, filters)
        selected = {d["document_id"] for d in docs}
        units = self._units(cfg)
        found = [u for u in units.values() if u["document_id"] in selected and u["kind"] == "rule" and control_id in u["references"]]
        missing = [d["document_id"] for d in docs if d.get("reference_index") != "complete"]
        result = {"status": "found" if found else "incomplete" if missing or self.index.skipped else "not_found",
                  "control_id": control_id, "results": [{k: u[k] for k in ("unit_id", "document_id", "source", "title", "location")} for u in found],
                  "incomplete_documents": missing, "skipped_sources": self.index.skipped}
        self._record(rule, stage, dict(result, call="lookup_rules", caller=component, version=version))
        return result

    def _retrieve(self, query, k, version, rule, component, stage, filters, *, lexical: bool) -> list:
        """Apply the same source selection and result contract to planning and full search."""
        if not isinstance(query, str) or not query.strip():
            raise InvalidArgument("query must be a non-empty string")  # GLB-12(c)
        cfg = self.configs.load(version)
        if k is None:
            k = cfg.get("default_k") or DEFAULT_K
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise InvalidArgument("k must be a positive integer")
        drop = excluded(self.index.sources, cfg.get("exclude_sources"))
        requested_filters = filters
        if requested_filters is not None:
            sources = [d["source"] for d in self._selected(cfg, requested_filters)]
            if not sources:
                self._record(rule, stage, {"call": "plan_search" if lexical else "search", "caller": component,
                                           "query": query, "version": version, "filters": requested_filters, "results": []})
                return []
            retrieval_filters = {"field": "meta.source", "operator": "in", "value": sources}
        else:
            retrieval_filters = {"field": "meta.source", "operator": "not in", "value": drop} if drop else None
        pool = max(k, cfg.get("candidate_k") or k * 4)
        docs = []
        if self.index.by_id:
            if lexical:
                docs = self._lexical_retriever().run(query=query, filters=retrieval_filters, top_k=pool)["documents"]
            else:
                out = self._query_pipeline().run({
                    "text_embedder": {"text": query},
                    "bm25_retriever": {"query": query, "filters": retrieval_filters, "top_k": pool},
                    "embedding_retriever": {"filters": retrieval_filters, "top_k": pool},
                })
                docs = out["joiner"]["documents"]
        docs = [dataclasses.replace(d, score=(d.score or 0.0) * weight_for(d.meta["source"], cfg.get("source_weights"))) for d in docs]
        docs = sorted(docs, key=lambda d: (-d.score, d.id))[:pool]
        if not lexical and cfg.get("rerank") and docs:
            docs = self.reranker.run(query=query, documents=docs, top_k=k)["documents"]
            docs = sorted(docs, key=lambda d: (-(d.score or 0.0), d.id))
        docs = docs[:k]
        results = [{"chunk_id": d.id, "text": d.content, "source": d.meta["source"],
                    "location": {"page": d.meta.get("page"), "chunk_index": d.meta["chunk_index"]},
                    "unit_id": d.meta.get("unit_id"), "document_id": d.meta.get("document_id"), "score": float(d.score or 0.0)} for d in docs]
        self._record(rule, stage, {"call": "plan_search" if lexical else "search", "caller": component, "query": query, "k": k, "version": version,
                                   "filters": requested_filters,
                                   "results": [{"chunk_id": r["chunk_id"], "unit_id": r["unit_id"], "source": r["source"], "score": r["score"]} for r in results]})
        return results

    def search(self, query, k, version, rule, component, stage, filters=None) -> list:
        """SR-02: Full hybrid retrieval with configured reranking."""
        return self._retrieve(query, k, version, rule, component, stage, filters, lexical=False)

    def plan_search(self, query, k, version, rule, component, stage, filters=None) -> list:
        """SR-02: Fast initial artifact navigation before a planning model call."""
        return self._retrieve(query, k, version, rule, component, stage, filters, lexical=True)

    def fetch(self, chunk_id, span, version, rule, component, stage) -> dict:
        """Concatenate complete same-source chunks at chunk_index +/-span (0–3)."""
        if isinstance(span, bool) or not isinstance(span, int) or not 0 <= span <= SPAN_MAX:
            raise InvalidArgument(f"span must be an integer 0..{SPAN_MAX}")
        doc = self.index.by_id.get(chunk_id)
        if doc is None:
            raise InvalidArgument(f"unknown chunk_id {chunk_id!r}")
        i = doc.meta["chunk_index"]
        chunks = [d for d in self.index.by_source[doc.meta["source"]] if i - span <= d.meta["chunk_index"] <= i + span]
        if doc.meta.get("unit_id"):
            chunks = [d for d in chunks if d.meta.get("unit_id") == doc.meta["unit_id"]]
        chunks.sort(key=lambda item: item.meta["chunk_index"])
        text, end, ranges = "", None, []
        for d in chunks:
            start = d.meta.get("split_idx_start")
            overlap = max(0, end - start) if end is not None and start is not None else 0
            begin = len(text) - overlap
            text += d.content[overlap:]
            ranges.append((d.id, begin, begin + len(d.content)))
            end = max(end or 0, start + len(d.content)) if start is not None else None
        left, right = 0, len(text)
        included = [{"chunk_id": ident, "start": max(left, begin) - begin,
                     "end": min(right, finish) - begin, "complete": left <= begin and finish <= right}
                    for ident, begin, finish in ranges if begin < right and finish > left]
        ids = [item["chunk_id"] for item in included]
        result = {"text": text[left:right], "chunk_ids": ids,
                  "truncated": False, "included_ranges": included}
        self._record(rule, stage, {"call": "fetch", "caller": component, "chunk_id": chunk_id, "span": span, "version": version,
                                   "results": [{"chunk_id": c, "source": doc.meta["source"]} for c in ids]})
        return result
