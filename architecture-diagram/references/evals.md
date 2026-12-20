# Evaluation cases

Run the same prompts with and without the skill; compare semantic correctness, readability, portability, and validation evidence (0–2 each, maximum 8). Do not grade merely by aesthetics.

1. SIM call box: App → backend → Agent → MCP → backend → device over WebSocket; direct device ↔ voice service; device ↔ telephone network. Expect an overview with distinct control/media edges and a sequence diagram with ACK separate from call result. No direct MCP-device edge.
2. Async job processing: API, queue, workers, storage, status events. Expect failure/retry branches and no invented exactly-once guarantees.
3. Dense microservices: 18 services and two deployment zones. Expect overview plus focused diagrams rather than minuscule labels; verified vs proposed components distinguished.
4. Review a broken SVG containing duplicate IDs, an unresolved marker reference and a clipped label. Expect structural checker failure and visual correction of clipping.

Record model/version, source input, artifacts, render tools, inspection status, and rubric scores. Tests 1–3 require a real coding agent run; this package does not claim they were performed.
