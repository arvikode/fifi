---
name: youtube-controls
urls: youtube.com
triggers: youtube, skip, ad, ads, commercial, video, song, music, play, pause, mute, unmute, fullscreen, captions, next
priority: 30
---
- On YouTube, "skip", "skip ad", "press skip", or "skip when it pops up" refers to the video player's Skip / Skip Ad button on pre-roll or mid-roll ads (which often has a 5-second countdown before becoming clickable).
- ALWAYS call `browser_skip_ad` for YouTube ad skipping; it automatically focuses the YouTube tab, waits briefly if an ad countdown is finishing, and clicks Skip as soon as it appears.
- To return to an already-open YouTube video or feed without opening a duplicate tab, use `switch_app("youtube")` or `browser_switch_tab("youtube")`.
- For picking videos on YouTube Home/Search, use `browser_click` with an ordinal ("second") or key title words, `browser_search(site="youtube")` to search, and `browser_scroll` to browse.
