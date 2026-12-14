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
   accessible UIA/world-state controls.
2. Open apps with `window_control(action="open", app_name=...)` (`notepad`,
   `paint`, `calculator`, `chrome`, etc.).
3. Prefer grounded `label` names from the screenshot or UIA tree for
   `click_screen` and `type_text`, and always inspect the returned screenshot +
   `[VERIFIED]` / `[VERIFY]` outcome before moving to the next step.
4. For Paint drawings, use `drag_screen` with batched strokes via
   `path="x1,y1->x2,y2; ..."` in normalized `[0..1000]` coordinates.
