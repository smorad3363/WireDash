"""Detection and penalty timing. The caller supplies anonymized origins and time."""
DEFAULT_POLICY = {
    "mode": "off",
    "switches": 4,
    "switch_window": 300,
    "quiet": 600,
    "stages": [
        {"incidents": 2, "window": 86400, "duration": 1800},
        {"incidents": 1, "window": 604800, "duration": 7200},
    ],
}


def validate(policy):
    def integer(container, field, low, high):
        value = container[field]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{field} must be between {low} and {high}")
        return value

    if policy["mode"] not in ("off", "observe", "enforce"):
        raise ValueError("Invalid sharing guard mode")
    stages = policy["stages"]
    if not isinstance(stages, list) or not 1 <= len(stages) <= 8:
        raise ValueError("Use 1 to 8 penalty stages")
    return {
        "mode": policy["mode"],
        "switches": integer(policy, "switches", 2, 64),
        "switch_window": integer(policy, "switch_window", 10, 86400),
        "quiet": integer(policy, "quiet", 10, 86400),
        "stages": [
            {
                "incidents": integer(stage, "incidents", 1, 100),
                "window": integer(stage, "window", 10, 2592000),
                "duration": integer(stage, "duration", 1, 604800),
            }
            for stage in stages
        ],
    }


def observe_origin(state, origin, now, policy, *, continuous=True):
    """Update an observation and return True at most once per episode."""
    previous = state.get("origin")
    if previous is None or not continuous or now < state.get("changed", 0):
        changed = state.get("changed", 0)
        latched = state.get("latched", False) and 0 <= now - changed < policy["quiet"]
        state.update(origin=origin, moves=[], changed=changed if latched else now, latched=latched)
        return False
    if origin == previous:
        return False

    quiet = now - state["changed"] >= policy["quiet"]
    latched = state["latched"] and not quiet
    moves = [] if quiet else [
        move for move in state["moves"] if now - move[0] < policy["switch_window"]
    ]
    moves = (moves + [[now, previous, origin]])[-policy["switches"]:]
    state.update(origin=origin, moves=moves, changed=now, latched=latched)
    if latched or len(moves) < policy["switches"]:
        return False
    path = [moves[0][1], *(move[2] for move in moves)]
    if len(set(path)) == len(path):
        return False
    state["latched"] = True
    return True


def apply_incident(state, now, stages):
    """Escalation windows start when the previous stage imposed a penalty."""
    if state.get("until", 0) > now:
        return
    index = state.get("stage", 0)
    anchor = state.get("anchor", 0)
    if index and now - anchor >= stages[index]["window"]:
        index, anchor = 0, 0
    stage = stages[index]
    incidents = [
        at for at in state.get("incidents", [])
        if at <= now and now - at < stage["window"] and (not index or at >= anchor)
    ]
    incidents.append(now)
    state.update(stage=index, anchor=anchor, incidents=incidents)
    if len(incidents) < stage["incidents"]:
        return
    state["until"] = now + stage["duration"]
    state["incidents"] = []
    if index < len(stages) - 1:
        state.update(stage=index + 1, anchor=now)
