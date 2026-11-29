# Generator reference guide

- Read the selected earlier STIG rule's complete Check and Fix before drafting a candidate. Use applicable executable templates; derive native commands from procedural text when needed.
- Use `catalog` to identify documents, `lookup_rules` for exact source links, `sections` and `read_section` for complete source units, and `search` or `fetch` when details are missing.
- Use run-specific document routes and confirmed interface facts as references. The Generator does not have a target execution tool in this workflow.
- Preserve published placeholders and provide concrete values through the offered placeholder-binding field when one is required.

<!-- FORBIDDEN_PATTERNS
(?i)\b(?:fabricated\s+evidence|invented\s+source)\b
-->
