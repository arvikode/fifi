---
name: youtube-controls
urls: youtube.com
triggers: youtube, skip, ad, ads, commercial, video, song, music, play, pause, mute, unmute, fullscreen, captions, next
priority: 30
---
- On YouTube, "skip", "skip ad", "press skip", or "skip when it pops up" refers to the video player's Skip / Skip Ad button on pre-roll or mid-roll ads (which often has a 5-second countdown before becoming clickable).
- To skip a playing YouTube ad, inspect/click the Skip button using active browser tools (`browser_snapshot` + `browser_click` on the Skip ref in Playwright MCP, or `browser_skip_ad` in legacy browser mode).
- To return to an already-open YouTube video or feed without opening a duplicate tab, use `browser_tabs` / `win_app` (or `switch_app("youtube")` / `browser_switch_tab("youtube")` in legacy mode).
- For picking visible videos/songs on YouTube Home or Search, call `browser_snapshot` (never type visible song titles into Chrome's address bar) and `browser_click` the matching `[ref=...]` video link.
