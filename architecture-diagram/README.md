# Architecture Diagram Skill

Portable Agent Skills directory for professional software diagrams. Copy the entire `architecture-diagram` directory to your agent's skill discovery path.

- Claude Code (project): `.claude/skills/architecture-diagram/`
- Codex (project): `.agents/skills/architecture-diagram/`
- Other agents: use their documented Agent Skills discovery path or explicitly ask them to read `SKILL.md`.

Example request: “Use architecture-diagram to inspect this repository and draw an SVG architecture overview and Mermaid sequence diagrams for the main flows. Save to docs/diagrams and render and inspect them.”

Python 3 is required only for the checker; optional PNG preview requires CairoSVG and a suitable font (e.g. Noto Sans CJK SC for Chinese). Mermaid rendering requires the project's renderer or Mermaid CLI. No dependency installation is performed automatically.

The checker is a structural lint, not a security sanitizer or geometric collision detector. Only render trusted diagrams. The sample SVG was structurally checked and visually reviewed in PNG form; the Mermaid example and real-agent evaluations have not been executed in this environment.

Specification: https://agentskills.io/specification
