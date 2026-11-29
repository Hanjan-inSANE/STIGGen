# skills/

The **reference skill scaffolds** for the three components (SKL-01–03) are `generator.md`, `verifier.md`, and `skill_manager.md`.

- Stable role and workflow instructions live in `prompts/system/<agent>.md` and are sent as the provider system instruction.
- These files contain short, product-independent reference guides for selecting tools and interpreting run-specific knowledge. Mandatory role rules and execution constraints live in `prompts/system/`. A copy of each guide is frozen under the run's `mutable/skills/<agent>/base.md`. That copy and the run-specific product section are sent together as a separate reference-skill user message; the forbidden-pattern block is never sent. Tool definitions come from the live MCP listing and are sent through the provider's structured tools field.
- The Generator guide condenses the writing process from MITRE SAF Training's [Anatomy of a STIG](https://mitre.github.io/saf-training/courses/guidance/04.html) and [Check and Fix](https://mitre.github.io/saf-training/courses/guidance/08.html). It contains no product examples.
- The final `<!-- FORBIDDEN_PATTERNS` … `-->` block in each file contains the regular expressions implementing its prohibitions: one per line, case-insensitive. Product section submission (SKF-03) checks these patterns. Unicode escapes preserve Korean-language checks without embedding Korean prose in the patterns.
- Product sections are not stored here. Each run stores versions at `runs/<run_id>/mutable/skills/<agent>/vNNN.md`. The combined reference skill text is the scaffold + a `<!-- PRODUCT_SECTION -->` line + the product section (SKF-01).
