# Mermaid conventions

Use plain `.mmd` files, without Markdown fences, for CLI rendering. Embed in a fenced `mermaid` block only when writing Markdown. Follow repository Mermaid version and avoid experimental syntax unless supported.

- Sequence diagrams: actors outside services, participants in reading order, `autonumber` when useful, `alt/else/end` for outcomes, `opt` for optional branches, and `loop` for repeated actions. Distinguish async events, immediate acknowledgments, and final results; don't imply a long-blocking request when the interface is async.
- Flowcharts: one main direction, short node labels, explicit decision labels, no unneeded reverse edges. Use subgraphs only when they clarify ownership.
- State diagrams: label transitions by event/condition; distinguish terminal states from reusable device states. Cover cancellation, errors, and normal completion if relevant.
- ER diagrams: use grounded cardinalities and domain names; mark unknown cardinality rather than inventing it.

If installed: `mmdc -i diagram.mmd -o diagram.svg` and inspect the SVG. The CLI is provided by `@mermaid-js/mermaid-cli`, not this skill. Use existing repository tooling first. If no renderer is available, keep the source and report that syntax/rendering is unverified. Avoid injecting raw HTML or untrusted data into labels.
