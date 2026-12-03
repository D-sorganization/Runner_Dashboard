---
issue: 4873
summary: "Deliver long chat stdin prompts from a writer thread so spawn_cli_process never blocks the event loop or deadlocks against a full stdout pipe (th_4d15783fb4dd)."
branch: "claude/chat-stdin-deadlock"
paths: "backend/staff/chat_streaming.py,tests/unit/test_chat_stdin_deadlock.py"
---
