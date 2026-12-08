# Pre-existing documentation review, 2026-12-08

This commit preserves documentation left on fix/task-expiry on 2026-12-06. It changes no runtime code, profile, service configuration or robot wiring.

- Rebrands user-facing documentation as AstrEX while retaining package and environment-variable names.
- Rewrites the overview/setup guide and renames the plugin specification to README_AstrEX插件系统规范.md.
- Updates the documented six plugin categories and capabilities.
- Distinguishes historical B00/B04 statements from subsequent implementations and fixes Markdown tables and stale deployment descriptions.
- Keeps README.legacy.md byte-for-byte equal to README.md at the original checkout base fe1037617a559383eeeb521143f206ba0e484713.

All relative Markdown file links in changed documents resolved at review. No references to the old specification filename remained in the current README, TECHNICAL.md or docs Markdown. One trailing space was removed from the new README.

This documentation comes from an older checkout. Current main has newer structured-action, natural-language-action and registered-action-directory sections, plus the completed timeout fix c7d42708505b4bb4800e69fb33ca58fddda37b30. Preserve those sections when integrating this documentation into main; do not blindly replace its README. The historical legacy README intentionally remains unchanged.

## Integration into main

The documentation commit 079646c was applied on top of current main rather than merging its old chat branch. README conflicts were resolved by keeping the redesign and main's current task boundaries, structured/natural-language action APIs, action directory and validation instructions. The optional chat section and directory entry were omitted because main does not contain that subsystem. README.legacy.md remains the unchanged historical snapshot. No runtime source or tests were changed by this integration.
