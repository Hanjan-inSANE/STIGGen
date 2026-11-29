# Generator reference guide

- Start with parsed earlier implementations supplied for the requirement. Read the selected rule's complete Check and Fix before drafting a candidate.
- Separate executable commands from finding conditions, configuration values, exceptions, and manual steps. Use the earlier executable templates when they apply; derive native commands from procedural text when no runnable template exists.
- Use `catalog` to identify documents, `lookup_rules` for exact source links, `sections` and `read_section` for complete source units, and `search` or `fetch` for missing details.
- Use `execute` to probe a target interface when needed. The workflow supplies the required Check, Fix, and follow-up Check observations.
- When command usage or options are uncertain, follow a verified reference-access pattern in the run-specific interface facts. Probe the target with `execute`, inspect its output, then choose the Check or Fix command.
- Preserve published placeholders and find concrete target values for execution. Run-specific document routes and interface facts help choose where to look; learned command patterns are reference material to adapt to the current requirement and observations.

<!-- FORBIDDEN_PATTERNS
(?i)\b(?:fabricated\s+evidence|invented\s+source)\b
-->
