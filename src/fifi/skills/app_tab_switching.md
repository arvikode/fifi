---
name: app-tab-switching
triggers: switch, back to, go back, focus, bring up, tab, tabs, browser, chrome, edge, notepad, calculator, vscode, window
priority: 20
---
- Use `switch_app` to jump seamlessly between desktop apps (Notepad, Calculator, VS Code), browsers (Chrome, Edge), or already-open browser site tabs (YouTube, GitHub, Google) without spawning duplicate windows or tabs.
- Use `browser_switch_tab` for `next`, `previous`, numbered (`1`, `2`), or named Chrome tabs.
- If the user asks for an action belonging to another open app/tab (e.g., skipping a YouTube ad while Notepad is active, or adding a note while YouTube is open), switch/target cleanly or chain tools in order.
