"""the ATIF-v1.8 rules that every written trajectory is checked against."""
from datetime import datetime

AGENT_ONLY = ("model_name", "reasoning_effort", "reasoning_content", "tool_calls", "metrics", "llm_call_count")


def atif_problems(document):
    """The ATIF-v1.8 rules a reader checks: sequential ids, resolvable call and subagent refs, agent-only fields."""
    problems, referenced = [], set()
    for i, step in enumerate(document["steps"], 1):
        if step["step_id"] != i:
            problems.append(f"step {i} has id {step['step_id']}")
        if step["source"] not in ("user", "agent", "system"):
            problems.append(f"step {i} has source {step['source']}")
        datetime.fromisoformat(step["timestamp"])
        if step["source"] != "agent":
            problems += [f"step {i} is {step['source']} with {name}" for name in AGENT_ONLY if name in step]
        calls = {call["tool_call_id"] for call in step.get("tool_calls", [])}
        for result in step.get("observation", {}).get("results", []):
            if result.get("source_call_id") not in calls | {None}:
                problems.append(f"step {i} answers an unknown call {result['source_call_id']}")
            referenced |= {ref["trajectory_id"] for ref in result.get("subagent_trajectory_ref", [])}
    embedded = [sub["trajectory_id"] for sub in document.get("subagent_trajectories", [])]
    if len(set(embedded)) != len(embedded) or set(embedded) != referenced:
        problems.append(f"embedded {embedded} but referenced {sorted(referenced)}")
    return problems + [p for sub in document.get("subagent_trajectories", []) for p in atif_problems(sub)]
