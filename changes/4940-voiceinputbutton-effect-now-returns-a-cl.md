---
issue: 4940
summary: "VoiceInputButton effect now returns a cleanup: detaches handlers and stops the SpeechRecognition instance on unmount and on effect re-run, so voice input cannot outlive the button"
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via automerge_guard"
branch: "qwen-ogl-3/4940-voice-cleanup"
---
