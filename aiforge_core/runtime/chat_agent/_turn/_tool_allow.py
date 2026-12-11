"""The tool allowlist of an agent-as-code run, enforced at call time.

``agent_defs.policy`` holds the run's allow/deny lists; this gate refuses a call
the definition does not permit BEFORE any other gate or the tool itself runs,
and tells the model which tools it has. Outside an agent run it never fires.
"""
from __future__ import annotations

import json


def gate(st, name, args):
    """Generator gate: "continue" when the call was refused, else None."""
    from aiforge_core.agent_defs import policy
    refused = policy.check_tool(name)
    if refused is None:
        return None
    yield {"type": "tool", "name": name, "args": args if isinstance(args, dict) else {},
           "result": refused}
    st.convo.append({"role": "user",
                     "content": f"OBSERVATION: {json.dumps(refused)}"})
    return "continue"
