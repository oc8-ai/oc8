"""D4 -- one nudge for a batch row that tries to finish without a result.

A run that is one row of a batch must call `submit_result`. If it tries to end
without having done so, the harness asks once; after that the run finishes and
the batch marks the row failed.
"""

from __future__ import annotations

RESULT_NUDGE_MAX_ROUNDS = 1

RESULT_REMINDER = (
    "This run is one row of a batch and has not submitted its result. "
    "Call submit_result now with the result columns filled in."
)
