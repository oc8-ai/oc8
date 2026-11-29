"""How a run ended, beyond its state, as a run-context marker.

Dependency-free on purpose: the engine writes the marker, notifications read
it, and neither may pull the other in.
"""

from __future__ import annotations

#: The run-context key a chat turn that ran out of steps carries. Its reply is
#: the wrap-up answer (agent/harness/wrap_up.py), not a fixed sentence, so code
#: that must tell this end apart from a plain answer reads the marker.
ENDED_REASON_KEY = "ended_reason"
STEP_LIMIT = "step_limit"

#: The output a run that is not a chat turn still ends with when its step loop
#: runs out (and every run recorded before the marker existed).
STEP_LIMIT_OUTPUT = "Reached step limit."

#: The outputs of a run stopped by its own limits (`oc8.agent.run_limits`):
#: its token limit, or the same call repeated without progress. Here, not
#: there, because notifications classify them and must not import the agent
#: package to do so.
TOKEN_LIMIT_OUTPUT = "Reached token limit."
NO_PROGRESS_OUTPUT = "Stopped: the same call kept repeating without progress."

#: The isolated runtime's step-limit wrap-up answer, kept on the run so a
#: retried /step after it returns the same answer, not the bare line.
WRAP_UP_ANSWER_KEY = "wrap_up_answer"
