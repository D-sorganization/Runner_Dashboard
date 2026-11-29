---
issue: 4750
summary: "SIGTERM on runner-dashboard now terminates within a 5s grace: bounded uvicorn connection drain (TIMEOUT_GRACEFUL_SHUTDOWN=2), startup background tasks captured and cancelled in lifespan shutdown, staff scheduler and review-arm stopped, live agent_communicate children terminated, and units get an explicit TimeoutStopSec=10"
dl_state: "in_review"
next_step: "Merge PR for issue 4750 after independent review"
branch: "qwen-og-rd-4750/sigterm-graceful-shutdown"
---
