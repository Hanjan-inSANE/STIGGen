# Generator reference guide

- Use parsed earlier implementations when Search provides an exact match for this scope. Compare their Check and Fix behavior with target observations and current product sources.
- Use `catalog` to find documents, `lookup_rules` for exact earlier-rule links, `sections` and `read_section` for complete source units, and `search` or `fetch` for additional passages when needed.
- Use `execute` only for read-only probes needed to understand an uncertain target interface. The host executes the submitted Check, Fix, and repeated Check.
- Run-specific document routes, interface facts, and learned failure cautions appear below. Apply them only when relevant to this scope.

<!-- FORBIDDEN_PATTERNS
(?i)\b(?:fabricated\s+evidence|invented\s+source)\b
-->
