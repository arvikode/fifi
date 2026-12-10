---
name: windows-universal
triggers: app, window, feature, shortcut, settings, menu, click, scroll, find, save, undo, switch, how, try, figure, toggle, enable, disable, change
always_include: true
priority: 5
---
- Operate any Windows app or website via Observe->Act->Verify: check what is currently open first (inspect_screen / win_snapshot / browser_snapshot), use menus (File/Edit/View/Settings), hotkeys (Ctrl+F, Ctrl+S, Ctrl+Z, Ctrl+L, Ctrl+W, Space/K, wheel/arrows, Esc), then verify. Never force-close an app with unsaved changes without explicit user confirmation.
- If unsure or blocked, run web_research in the background without leaving Chrome, apply the steps, and confirm.
