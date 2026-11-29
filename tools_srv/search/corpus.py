"""SR-01/02: Source-preserving document catalog, sections and exact reference lookup."""
import hashlib
import html
import json
import re
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

CORPUS_REVISION = 56
TEXT_SUFFIXES = {".md", ".txt", ".html", ".htm", ".json", ".csv"}
SUPPORTED = TEXT_SUFFIXES | {".pdf", ".xml", ".zip"}
TOKEN = re.compile(r"(?<![\w.-])[A-Za-z0-9]+(?:[-_.:][A-Za-z0-9]+)+(?![\w.-])")


def ident(source):
    """SR-01: Stable document identity independent of product and model names."""
    return hashlib.sha256(source.encode()).hexdigest()[:16]


def local(tag):
    """SR-01: Read format element names independently of namespace revision."""
    return tag.rsplit("}", 1)[-1].lower()


def content(node):
    """SR-01: Preserve source text and nested markup text without interpreting commands."""
    return "" if node is None else "".join(node.itertext()).strip()


def child(node, name):
    """SR-01: Locate one immediate format field."""
    return next((x for x in node if local(x.tag) == name), None)


def xml_units(raw):
    """SR-01: Extract standard rule records; otherwise retain the complete XML text."""
    root = ET.fromstring(raw)
    title, version = content(child(root, "title")), content(child(root, "version"))
    parents = {node: parent for parent in root.iter() for node in parent}
    units = []
    for rule in root.iter():
        if local(rule.tag) != "rule":
            continue
        fields = {
            "rule_id": rule.get("id", ""), "title": content(child(rule, "title")),
            "version": content(child(rule, "version")),
            "description": content(child(rule, "description")),
            "check": "\n".join(content(x) for x in rule.iter() if local(x.tag) == "check-content"),
            "fix": "\n".join(content(x) for x in rule if local(x.tag) in ("fixtext", "fix")),
        }
        refs = [content(x) for x in rule.iter() if local(x.tag) in ("reference", "ident", "version")]
        refs.extend(value for x in rule.iter() if local(x.tag) in ("reference", "ident") for value in x.attrib.values())
        refs.append(rule.get("id", ""))
        ancestor = parents.get(rule)
        while ancestor is not None and ancestor is not root:
            if local(ancestor.tag) == "group":
                refs.append(content(child(ancestor, "title")))
            ancestor = parents.get(ancestor)
        # References can occur in nested description markup. Preserve exact tokens, never infer equivalence.
        refs.extend(TOKEN.findall(html.unescape(fields["description"])))
        refs.extend(TOKEN.findall(html.unescape(content(rule))))
        refs.extend(TOKEN.findall(" ".join(refs)))
        refs = sorted(set(x for x in refs if x))
        fields["references"] = refs
        fields["severity"] = rule.get("severity", "")
        units.append({"kind": "rule", "title": fields["title"], "text": ET.tostring(rule, encoding="unicode"),
                      "index_text": json.dumps(fields, ensure_ascii=False),
                      "fields": fields, "references": refs, "location": {"element_id": rule.get("id")}})
    if not units:
        units = [{"kind": "section", "title": title, "text": ET.tostring(root, encoding="unicode"), "references": [], "location": {}}]
    return {"title": title, "edition": version, "format": "xml", "reference_index": "complete" if any(u["kind"] == "rule" for u in units) else "unavailable"}, units


def extract(source, path):
    """SR-01: Extract source units without losing rule boundaries or silently skipping archive members."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".xml":
        return xml_units(path.read_bytes())
    if suffix == ".zip":
        units, members = [], []
        with zipfile.ZipFile(path) as archive:
            for item in archive.infolist():
                if item.is_dir():
                    continue
                if Path(item.filename).suffix.lower() != ".xml":
                    members.append({"source": item.filename, "status": "unsupported"})
                    continue
                if item.file_size > 32 * 1024 * 1024:
                    members.append({"source": item.filename, "status": "too_large"})
                    continue
                try:
                    meta, found = xml_units(archive.read(item))
                except (ET.ParseError, ValueError) as exc:
                    members.append({"source": item.filename, "status": "unreadable", "reason": str(exc)})
                    continue
                members.append({"source": item.filename, "status": meta["reference_index"]})
                for unit in found:
                    unit["location"]["member"] = item.filename
                    unit["edition"] = meta.get("edition", "")
                    units.append(unit)
        if not units:
            raise ValueError("archive contains no readable supported documents")
        complete = members and all(m["status"] == "complete" for m in members)
        return {"title": path.stem, "format": "zip", "members": members,
                "reference_index": "complete" if complete else "partial"}, units
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(path)
        units = [{"kind": "section", "title": f"Page {i + 1}", "text": page.extract_text() or "",
                  "references": [], "location": {"page": i + 1}} for i, page in enumerate(reader.pages)]
        return {"title": str((reader.metadata or {}).get("/Title") or path.stem), "format": "pdf", "reference_index": "unavailable"}, units
    text = path.read_text(encoding="utf-8-sig")
    if suffix in (".html", ".htm"):
        text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", "", text)
        text = re.sub(r"(?is)<h([1-6])\b[^>]*>(.*?)</h\1>", lambda m: "\n# " + re.sub(r"<[^>]+>", "", m[2]) + "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", text))
    parts = re.split(r"(?m)^(#{1,6}\s+[^\n]+)\n", text)
    units = []
    for i in range(0, len(parts), 2):
        heading = path.stem if i == 0 else parts[i - 1].lstrip("# ").strip()
        body = parts[i] if i == 0 else parts[i - 1] + "\n" + parts[i]
        if body.strip():
            units.append({"kind": "section", "title": heading, "text": body, "references": [], "location": {"section": len(units)}})
    return {"title": path.stem, "format": suffix.lstrip("."), "reference_index": "unavailable"}, units


def build_catalog(files):
    """SR-01: Record extraction failures and keep full immutable source units beside retrieval chunks."""
    documents, units = [], {}
    for source, path, digest in files:
        doc_id = ident(source)
        try:
            metadata, found = extract(source, path)
            found = [u for u in found if u["text"].strip()]
            if not found:
                raise ValueError("no text extracted")
        except Exception as exc:
            documents.append({"document_id": doc_id, "source": source, "sha256": digest,
                              "extraction_status": "unreadable", "reference_index": "unavailable",
                              "reason": f"{type(exc).__name__}: {exc}", "sections": []})
            continue
        sections = []
        for i, unit in enumerate(found):
            uid = f"{doc_id}:u{i}"
            unit.update(unit_id=uid, document_id=doc_id, source=source)
            units[uid] = unit
            sections.append({k: unit[k] for k in ("unit_id", "kind", "title", "location")})
        documents.append(dict(metadata, document_id=doc_id, source=source, sha256=digest,
                              extraction_status="readable", sections=sections))
    return {"revision": CORPUS_REVISION, "documents": documents, "units": units}
