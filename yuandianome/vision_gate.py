"""Experimental activity-window gate for a future vision detector.

This module intentionally knows nothing about objects.  It turns a stream of
per-frame change scores into candidate "first activity -> last activity"
windows.  A real detector / hand-item classifier still has to provide the
scores; this is only the timing state machine shared by the prototype.
"""

from __future__ import annotations


class ActivityEventGate:
    """Collect frame-change scores into one window from first to last activity.

    The caller passes a timestamp and a change fraction (0..1) for each sample.
    A sample at or above ``threshold`` counts as activity.  Once active, the
    window stays open until ``quiet_s`` seconds have passed without another
    active sample.  The event's ``end_s`` is the time of the last activity,
    not the later quiet timeout, so the uploaded window ends at the last item.
    """

    def __init__(self, threshold: float = 0.002, quiet_s: float = 2.0):
        if threshold <= 0 or quiet_s <= 0:
            raise ValueError("threshold and quiet_s must be positive")
        self.threshold = float(threshold)
        self.quiet_s = float(quiet_s)
        self.current: dict | None = None
        self.events: list[dict] = []

    def feed(self, timestamp_s: float, changed_fraction: float) -> list[dict]:
        actions: list[dict] = []
        active = changed_fraction >= self.threshold
        if self.current is None:
            if not active:
                return actions
            self.current = {"start_s": timestamp_s, "last_activity_s": timestamp_s,
                            "end_s": None, "changed_frames": 1,
                            "peak_change": changed_fraction}
            actions.append({"type": "start", "event": dict(self.current)})
            return actions

        if active:
            self.current["last_activity_s"] = timestamp_s
            self.current["changed_frames"] += 1
            self.current["peak_change"] = max(self.current["peak_change"], changed_fraction)
        elif timestamp_s - self.current["last_activity_s"] >= self.quiet_s:
            self.current["end_s"] = self.current["last_activity_s"]
            self.current["duration_s"] = round(
                self.current["end_s"] - self.current["start_s"], 6)
            event = self.current
            self.events.append(event)
            self.current = None
            actions.append({"type": "end", "event": event})
        return actions

    def flush(self) -> dict | None:
        """Close an active window at its last activity (e.g. door closed)."""
        if self.current is None:
            return None
        self.current["end_s"] = self.current["last_activity_s"]
        self.current["duration_s"] = round(
            self.current["end_s"] - self.current["start_s"], 6)
        event = self.current
        self.events.append(event)
        self.current = None
        return event
