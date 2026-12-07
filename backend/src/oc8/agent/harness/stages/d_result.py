"""D4 -- one nudge for a run that tries to finish without its structured result.

A run whose context requests a structured result (`agent.result_request`: a
batch row, a flow stage) must call `submit_result`. If it tries to end without
having done so, the harness asks once; after that the run finishes and its
batch or flow records it as failed.
"""

from __future__ import annotations

RESULT_NUDGE_MAX_ROUNDS = 1

RESULT_REMINDER = (
    "This run must submit a structured result and has not done so yet. "
    "Call submit_result now with the result fields filled in."
)
