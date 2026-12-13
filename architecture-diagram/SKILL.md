---
name: architecture-diagram
description: Create, redraw, or review polished, editable software architecture diagrams, system design diagrams, deployment topologies, data flows, sequence diagrams, and state machines. Use for architecture documentation, technical design reviews, README diagrams, system visualization, 架构图, 系统拓扑, 流程图, 时序图, and 状态机. Prefer deliberately laid-out SVG for overview diagrams and Mermaid for behavioral diagrams; render and inspect before delivery.
metadata:
  version: "1.1.0"
---

# Architecture Diagram

Produce accurate technical diagrams with the lightweight, conversational, inline visual character of modern chat interfaces, not decorative illustrations. Default to model-authored native SVG with explicit geometry, rather than an automated graph layout or a required diagram IR. Keep source files editable and use the user's language and repository conventions.

## Workflow

1. **Discover:** Read the user's requirements and, when available and relevant, the repository's README, design docs, entry points, deployment manifests, and service interfaces. Distinguish verified facts from proposed components. Never infer an undocumented service or protocol as fact.
2. **Model:** Identify the diagram audience, system boundary, actors, components, responsibilities, trust/deployment zones, and directed relationships. For each edge record source, destination, direction, meaning, and protocol (if known). Separate control, media/data, and event paths only when meaningful. Establish a reading direction.
3. **Choose format:** Use native SVG with explicit positions and orthogonal connectors for architecture, infrastructure, deployment, data-path overviews, and high-quality custom diagrams. Use Mermaid `sequenceDiagram`, `flowchart`, `stateDiagram-v2`, or `erDiagram` for behavior and relationships. Respect an explicitly requested format. For very dense diagrams split into overview and focused views rather than shrinking text.
4. **Layout:** Read [visual-design.md](references/visual-design.md). Default to the compact inline profile defined there. Sketch node positions, group bounds, and edge corridors before writing markup. Keep aligned columns, generous gaps, and consistent node sizes. Draw edges behind nodes; connect to actual node borders. Keep labels away from nodes and other connectors. Use color semantically, with a legend only when useful.
5. **Generate:** For SVG follow [inline-architecture-example.svg](assets/inline-architecture-example.svg) as the default visual exemplar: compact layered composition, muted tinted surfaces, thin semantic borders, compact text hierarchy, direct orthogonal paths and a transparent canvas on a known light surface. Use [architecture-example.svg](assets/architecture-example.svg) for wider standalone documentation when appropriate. Borrow visual patterns, not example topology. Create a self-contained SVG with `viewBox`, `<title>`, `<desc>`, standard shapes and text. Use a fixed high-contrast light background for standalone viewing on an unknown surface, or an explicitly tested theme-specific variant; transparency alone does not enable dark mode. Use inline SVG presentation attributes; no scripts, style elements, foreignObject, image elements, animations, remote fonts, or external references. For Mermaid read [mermaid.md](references/mermaid.md) and adapt the example. Never substitute a bitmap for editable source.
6. **Validate and inspect:** Run `python3 <skill-dir>/scripts/check_svg.py <diagram.svg>` (optional `--png <preview.png>` requires CairoSVG). For Mermaid use a project-provided Mermaid renderer or `mmdc -i diagram.mmd -o diagram.svg` if installed. Inspect a rendered preview on the intended background at normal size and approximately 720px wide (also narrower if the user targets mobile) using an available image/browser tool. Check the actual geometry, labels, marker directions, group boundaries, missing edges, and fonts. Fix and rerender. If renderer or image inspection is unavailable, report the gap; never claim visual validation just because XML parses. Do not install dependencies or access the network without permission where required.
7. **Deliver:** Follow existing docs conventions; default to `docs/diagrams/` with descriptive names, SVG/MMD sources and optional PNGs. Update README or relevant docs only when requested or within the agreed task. Provide relative links or Markdown embeds, and prefer inline preview adjacent to relevant prose where the host supports it. If the host does not render SVG inline, provide a PNG preview and editable SVG source instead. State assumptions and verification limitations. Preserve existing unrelated files.

## Quality gate

- Semantic accuracy: node responsibilities, direction, protocols, control flow, failure branches, and boundaries agree with the source material.
- Readability: titles and labels readable at normal display size; no overlap, clipping, dangling arrows, or unexplained crossings.
- Visual consistency: semantic color, aligned grid, repeated styles, clear grouping, no gratuitous gradients or effects.
- Portability: SVG works as a standalone image (including README image embedding); Mermaid source is valid for the chosen renderer; no remote assets.
- Verification: structural checks plus visual inspection where supported; explicitly distinguish what has and has not been verified.

For evaluation tasks use [evals.md](references/evals.md). Do not copy example architecture facts into unrelated projects.
