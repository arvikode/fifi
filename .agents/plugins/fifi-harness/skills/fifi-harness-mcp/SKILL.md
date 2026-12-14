---
name: fifi-harness-mcp
description: >-
  Operate Windows desktop applications and Chrome directly using the FifiHarness
  MCP server tools (inspect_screen, click_screen, drag_screen, type_text,
  window_control, browser_action, calculator_math) with screenshot verification.
---

# Using FifiHarness MCP Tools

When `fifi-harness` MCP tools are connected:

1. Call `inspect_screen` first to capture a fresh `1920x1080` screenshot plus
   accessible UIA/world-state controls (pass `query=...` to get normalized `@norm(x, y)`
   matches for UI elements beyond the compact summary).
2. Open apps with `window_control(action="open", app_name=...)` (`notepad`,
   `paint`, `calculator`, `chrome`, etc.).
3. Pass `app_name` (e.g. `app_name="paint"`) on `click_screen`, `drag_screen`,
   `scroll_screen`, `type_text`, and `press_hotkey` when automating a specific window
   so FifiHarness keeps that window in the foreground before injecting input.
4. Prefer grounded `label` names from the screenshot or UIA tree for
   `click_screen` and `type_text`, and set `coordinate_only=True` on `click_screen`
   when clicking raw pixels on a non-UIA drawing surface (such as Paint canvas fills).
5. For Paint drawings, use `drag_screen` with batched strokes (up to 36 per call)
   via `path="x1,y1->x2,y2; ..."` in normalized `[0..1000]` coordinates, scaling
   circles/arcs for the 16:9 screen aspect ratio (`dx ≈ 0.5625 * dy`).
