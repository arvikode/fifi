---
name: email-gmail
apps: chrome, msedge, gmail
urls: mail.google.com
triggers: email, gmail, mail, inbox, draft, compose, subject, recipient, send, reply, forward
priority: 35
---
- Always switch to an already-open Gmail/Inbox tab (`browser_action(action='switch_tab', value='Gmail')`) before navigating to `mail.google.com`.
- Click `Compose` (`click_screen`), then fill one logical section cleanly: pass `label='To'` (with `press_enter=True`) first, then `label='Subject'` (`press_enter=False`), then `label='Message body'`.
- Verify visually on the returned screenshot that text appeared inside the intended box (`To`, `Subject`, `Message body`). If misplaced, undo (`ctrl+z`) or clear (`clear_first=True`) before retrying. Never click `Send` without explicit user confirmation.
