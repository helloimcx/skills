# Visual design rules

## Information architecture
- A diagram should answer one question: component structure, deployment, data movement, or runtime behavior. Use a separate view for another question when it would crowd the overview.
- Choose top-to-bottom for layered architecture, left-to-right for pipelines, and swimlanes for multi-party interaction. Use containers for genuine boundaries, not arbitrary decoration.
- Draw external actors outside the system. Label only known protocols; label proposed interfaces as proposed. Bidirectional arrows imply real bidirectional interaction; use distinct arrows when request and event semantics differ.

## SVG layout
- Start with a 960–1440 unit-wide viewBox for typical desktop architecture diagrams, adjust height to content. Use a 4/8-unit grid, outside padding 24–40, group padding 24–32, and 28–64 unit corridors between major nodes. Prefer fewer nodes or a wider canvas over tiny fonts.
- Typical title 24–30, group title 15–18, node title 16–20, subtitle 13–15, edge label 12–14. Test at the actual displayed size: at 720px display width a 1200-unit canvas scales fonts to 60%; if too small, simplify the diagram or provide a full-width source link.
- Use solid white or explicitly chosen background, 1–1.5 unit strokes, 6–10 unit corner radius, no shadow by default. Use a font stack like Noto Sans CJK SC, PingFang SC, Arial, sans-serif. SVG text does not automatically wrap; insert `<tspan>` lines deliberately and inspect the result with available fonts.
- Use native `rect`, `path`, `line`, `text`, `tspan`, `g`, and `marker`. Draw background/group boundaries, then edges, then nodes, then edge labels. Route with H/V segments, avoid crossing boxes and their titles. Attach arrows to node borders; use `orient="auto-start-reverse"` for genuinely bidirectional edges. Some renderers handle marker-start inconsistently; inspect both arrowheads and use explicit triangle paths when necessary. Use marker colors that match strokes and marker references that resolve. Avoid unnecessary diagonals and shared trunks that imply ambiguous relationships.
- Label edges on clear open space. A small background behind a label can improve legibility but must not obscure other relationships. Use dashed edges for an explicitly defined distinction, not randomly.

## Default palette (light)

| Role | Stroke/text accent | Surface |
|---|---|---|
| Neutral / external | #64748b | #f8fafc |
| Control / infrastructure | #2563eb | #eff6ff |
| AI / orchestration | #7c3aed | #f5f3ff |
| Media / data | #047857 | #ecfdf5 |
| Warning / failure (if used) | #b45309 | #fffbeb |

Primary text #172033, secondary #475569, border #cbd5e1, canvas #ffffff. Do not rely on color alone. If dark mode is explicitly requested use a separate tested palette, not a CSS inversion. Avoid low contrast tinted text.

## Review checklist
1. Can a reader identify the main path without reading the explanation?
2. Are every node and arrow necessary, and each known direction correct?
3. Are all labels readable, including Chinese characters, at target scale?
4. Are arrows attached to intended nodes, no unintended crossings or hidden segments?
5. Are group headings clear and contained nodes inside their boundaries?
6. Does a standalone viewer and README rendering preserve the design?
