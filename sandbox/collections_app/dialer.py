"""Dialer: places calls through a mock telephony provider.

Calls are only allowed inside the calling window. The window comes from
config (keys calling_window_start / calling_window_end, optionally overridden
per team as calling_window_end.<team>). The window is a regulatory control
(RBI Fair Practices Code for recovery agents: no calls before 08:00 or after
19:00), owned by Compliance.
"""
from __future__ import annotations


def window_for(config: dict, team: str | None = None) -> tuple[str, str]:
    start = config.get(f"calling_window_start.{team}") or config["calling_window_start"]
    end = config.get(f"calling_window_end.{team}") or config["calling_window_end"]
    return start, end


def can_call(local_hhmm: str, config: dict, team: str | None = None) -> tuple[bool, str]:
    """Return (allowed, reason). local_hhmm is IST 'HH:MM'."""
    start, end = window_for(config, team)
    if start <= local_hhmm < end:
        return True, "OK"
    return False, "OUTSIDE_CALLING_WINDOW"


def pacing_ratio(config: dict, team: str) -> float:
    """Lines dialled per available agent."""
    return float(config.get(f"dialer_pacing_ratio.{team}") or config.get("dialer_pacing_ratio", 2.5))
