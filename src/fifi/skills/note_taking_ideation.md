---
name: note-taking-ideation
apps: notepad, notepad.exe
triggers: note, notes, notepad, ideate, ideation, pointer, pointers, bullet, bullets, organize, rearrange, revisit, summarize, outline
priority: 25
---
- When the user says "take notes", "start taking notes", "take a note", or "add to my notes", use `notes_action` (never dump raw verbatim speech with `desktop_type`).
- Notes live visibly in Windows Notepad as structured, numbered pointers with concise sub-bullets—summarize spoken thoughts cleanly instead of transcribing filler words.
- Support revisiting earlier pointers ("go back to the first point", "under X add...") and periodically reviewing/rearranging pointers so the note stays readable and coherent.
- If the user switched away (e.g. to YouTube) and asks to take notes again, resume the remembered active note session in Notepad instead of overwriting or forgetting prior context.
