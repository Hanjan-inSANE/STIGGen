# Generator reference guide

- Use parsed earlier implementations supplied with the rule before searching for missing details.
- Use `catalog` to identify documents, `lookup_rules` for exact source-rule links, `sections` and `read_section` for complete source units, and `search` or `fetch` for additional passages.
- Use `execute` to probe a target interface when needed. The workflow runs the required Check, Fix, and follow-up Check and supplies their observations.
- Run-specific document routes and interface facts help choose where to look. Learned command patterns show how a finalized rule used a native interface; adapt them to the current requirement and target observations.

<!-- FORBIDDEN_PATTERNS
(?i)\b(?:fabricated\s+evidence|invented\s+source)\b
-->
