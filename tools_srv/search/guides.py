"""SR-03/HM-02: Validate bounded agent-authored navigation metadata against immutable source spans."""
import jsonschema

SHORT = {"type": "string"}
GUIDES_SCHEMA = {"type": "array", "items": {
    "type": "object", "additionalProperties": False,
    "required": ["document_id", "summary", "search_hint", "evidence_units"],
    "properties": {
        **{key: SHORT for key in ("document_type", "product", "product_version", "summary", "search_hint")},
        "document_id": {**SHORT, "description": "Copy a document_id from the Search catalog; it selects one document."},
        "evidence_units": {"type": "array", "minItems": 1, "items": {"type": "string"},
                           "description": "Verified unit_id values from this document's source sections. Omit the entire guide if none is available."},
        "rules": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["rule_id", "control_ids", "parts"],
            "properties": {"rule_id": {**SHORT, "description": "The source rule's own rule_id copied from the original text, not its unit_id."},
                           "control_ids": {"type": "array", "minItems": 1, "items": SHORT},
                           "parts": {"type": "array", "minItems": 1, "items": {
                               "type": "object", "additionalProperties": False, "required": ["unit_id"],
                               "anyOf": [{"required": ["start", "end"]}, {"required": ["start_text", "end_text"]}],
                               "properties": {"unit_id": {**SHORT, "description": "The catalog source unit_id containing this rule text span."},
                                              "start": {"type": "integer", "minimum": 0}, "end": {"type": "integer", "minimum": 1},
                                              "start_text": {"type": "string", "minLength": 1}, "end_text": {"type": "string", "minLength": 1}}}}}}}
    }}}


def resolve_span(part, text):
    """SR-03: Resolve exact unique boundary quotes so agents need not calculate character offsets."""
    if "start_text" in part or "end_text" in part:
        first, last = part.get("start_text", ""), part.get("end_text", "")
        if not first or not last or text.count(first) != 1 or text.count(last) != 1:
            raise ValueError("source boundary quotes must each occur exactly once")
        start, end = text.index(first), text.index(last) + len(last)
    else:
        start, end = part["start"], part["end"]
    if not 0 <= start < end <= len(text):
        raise ValueError("source span lies outside original text")
    return start, end


def validate_guides(guides, catalog=None):
    """SR-03: Reject fabricated source IDs, references and text offsets; guides remain model claims."""
    try:
        jsonschema.validate(guides, GUIDES_SCHEMA)
    except jsonschema.ValidationError as exc:
        return ["invalid document guide: " + exc.message]
    if catalog is None:
        return []
    units = catalog["units"]
    documents = {d["document_id"] for d in catalog["documents"]}
    errors, seen = [], set()
    for guide in guides:
        did = guide["document_id"]
        if did in seen or did not in documents:
            errors.append("duplicate or unknown document_id")
        seen.add(did)
        if any(ref not in units or units[ref]["document_id"] != did for ref in guide["evidence_units"]):
            errors.append("guide evidence must reference actual sections of its document")
        for link in guide.get("rules", []):
            excerpts = []
            for part in link["parts"]:
                unit = units.get(part["unit_id"])
                if not unit or unit["document_id"] != did:
                    errors.append("rule parts must reference valid original text ranges in one document")
                else:
                    try:
                        start, end = resolve_span(part, unit["text"])
                    except ValueError as exc:
                        errors.append(str(exc))
                    else:
                        excerpts.append(unit["text"][start:end])
            text = "\n".join(excerpts)
            from tools_srv.search.corpus import TOKEN
            tokens = set(TOKEN.findall(text))
            absent = [ref for ref in [link["rule_id"], *link["control_ids"]]
                      if ref not in tokens and ref not in text.split()]
            if absent:
                errors.append(f"document {did!r}, rule {link['rule_id']!r}: identifiers {absent!r} "
                              "must occur exactly in the original selected text")
    return errors
