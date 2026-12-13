# Architecture Diagram Skill

Portable Agent Skills directory for professional software diagrams, with a default compact, ChatGPT-web-inspired SVG style. The model authors the geometry directly; there is no mandatory graph IR or layout engine.

![Compact inline architecture example](assets/inline-architecture-example.svg)

The compact example is intended for a light surface. For dark or unknown surfaces use a validated theme-specific or explicit-background variant. Inline display depends on the host; the editable SVG can always be delivered as a file. Copy the entire `architecture-diagram` directory to your agent's skill discovery path.

- Claude Code (project): `.claude/skills/architecture-diagram/`
- Codex (project): `.agents/skills/architecture-diagram/`
- Other agents: use their documented Agent Skills discovery path or explicitly ask them to read `SKILL.md`.

Example request: “Use architecture-diagram to inspect this repository and draw an SVG architecture overview and Mermaid sequence diagrams for the main flows. Save to docs/diagrams and render and inspect them.”

Python 3 is required only for the checker; optional PNG preview requires CairoSVG and a suitable font (e.g. Noto Sans CJK SC for Chinese). Mermaid rendering requires the project's renderer or Mermaid CLI. No dependency installation is performed automatically.

The checker is a structural lint, not a security sanitizer or geometric collision detector. Only render trusted diagrams. Both SVG examples have passed structural checks and PNG rendering; the compact example was inspected on a light background during development; the Mermaid example and real-agent evaluations have not been executed in this environment.

Specification: https://agentskills.io/specification
