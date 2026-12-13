# Visual design rules

## Information architecture
- A diagram should answer one question: component structure, deployment, data movement, or runtime behavior. Use a separate view for another question when it would crowd the overview.
- Choose top-to-bottom for layered architecture, left-to-right for pipelines, and swimlanes for multi-party interaction. Use containers for genuine boundaries, not arbitrary decoration.
- Draw external actors outside the system. Label only known protocols; label proposed interfaces as proposed. Bidirectional arrows imply real bidirectional interaction; use distinct arrows when request and event semantics differ.

## Default profile: conversational inline SVG

Use this profile for diagrams intended to appear inside chat responses, Markdown, or narrow documentation columns. The goal is to approximate the visible style of ChatGPT web diagrams using portable SVG, not reproduce a proprietary rendering system.

- Start around 680–760 units wide (740 is a useful reference), with content-driven height, 10–16 units outer margin, 16–24 units between groups and 24–50 units between sibling nodes. Prefer compact composition and split crowded diagrams rather than making text smaller.
- At that viewBox scale, typical node titles are 13–15 units, weight 600; secondary descriptions 11–12; group headers 12–13; edge labels 10.5–12. These are baseline values for a roughly 740px-wide display, not universal font sizes. Inspect actual display sizes and simplify or provide full-size access when necessary.
- Use 6–8 unit rounded rectangles; strokes 1–1.5 units; group outlines at 35–50% opacity. Group fill opacity 3–7%, node fill 7–12%, no shadows, gradients, or oversized banners. Keep geometry rectilinear with generous edge corridors.
- Suggested accents: control blue #3981d5, AI purple #8b5cf6, media green #15966c, neutral #94a3b8. Use darker label colors on light backgrounds (#263244 primary, #475569 secondary; #2869b4 blue and #087d56 green). Keep accents consistent and use text or line patterns so color is not the only distinction.
- Use transparent canvas only on a known compatible host background. On unknown backgrounds use an explicit light canvas. Dark mode requires a separately validated dark palette or a trusted host theme integration; do not promise automatic theme adaptation from a transparent SVG or currentColor in an external image. For browser embedding use normal responsive image sizing (max-width: 100%; height: auto).
- Make a marker for each semantic edge color. If bidirectional arrows are needed, explicit reversed start markers with orient="auto" are portable across renderers that do not support auto-start-reverse. Put edges behind nodes, label in open corridors, and inspect both arrowheads.
- Match the visual structure to the content; do not force every diagram into three tiers. Use a separate compact legend if needed and let surrounding prose carry the title and explanation. Do not add a giant title or legend to every figure.
- See [inline-architecture-example.svg](../assets/inline-architecture-example.svg) for the reference visual. A wider canvas profile below remains available for large technical documentation.

## Wider standalone SVG layout
- Start with a 960–1440 unit-wide viewBox for typical desktop architecture diagrams, adjust height to content. Use a 4/8-unit grid, outside padding 24–40, group padding 24–32, and 28–64 unit corridors between major nodes. Prefer fewer nodes or a wider canvas over tiny fonts.
- Typical title 24–30, group title 15–18, node title 16–20, subtitle 13–15, edge label 12–14. Test at the actual displayed size: at 720px display width a 1200-unit canvas scales fonts to 60%; if too small, simplify the diagram or provide a full-width source link.
- Use solid white or explicitly chosen background, 1–1.5 unit strokes, 6–10 unit corner radius, no shadow by default. Use a font stack like Noto Sans CJK SC, PingFang SC, Arial, sans-serif. SVG text does not automatically wrap; insert `<tspan>` lines deliberately and inspect the result with available fonts.
- Use native `rect`, `path`, `line`, `text`, `tspan`, `g`, and `marker`. Draw background/group boundaries, then edges, then nodes, then edge labels. Route with H/V segments, avoid crossing boxes and their titles. Attach arrows to node borders; use `orient="auto-start-reverse"` for genuinely bidirectional edges. Some renderers handle marker-start inconsistently; inspect both arrowheads and use explicit triangle paths when necessary. Use marker colors that match strokes and marker references that resolve. Avoid unnecessary diagonals and shared trunks that imply ambiguous relationships.
- Label edges on clear open space. A small background behind a label can improve legibility but must not obscure other relationships. Use dashed edges for an explicitly defined distinction, not randomly.

## Wider standalone palette (light)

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
