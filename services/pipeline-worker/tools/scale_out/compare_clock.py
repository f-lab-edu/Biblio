"""Put k6's fixed deadlines and local samples on one elapsed axis, preserving all wall times."""
import numpy as np


class SampleClock:
    """Use the paired wall/monotonic readings taken once per second by the observer."""

    def __init__(self, samples, anchor):
        self.wall = np.array([r["t"] for r in samples])
        self.mono = np.array([r["mono"] for r in samples])
        if not (np.all(np.diff(self.wall) > 0) and np.all(np.diff(self.mono) > 0)):
            raise ValueError("Non-increasing sample clock; inspect the raw readings before use")
        self.offset = self.wall - self.mono
        self.anchor_offset = float(np.interp(anchor, self.wall, self.offset))

    def relative_time(self, timestamp):
        correction = self.anchor_offset - np.interp(timestamp, self.wall, self.offset)
        return float(timestamp + correction)

    def as_wall_time(self, monotonic):
        return float(monotonic + np.interp(monotonic, self.mono, self.offset))

    def as_elapsed_time(self, monotonic):
        return monotonic + self.anchor_offset

    def align_traffic(self, result, requests):
        # The kth due time is still the original k6 deadline, even for late sends.
        for request in requests:
            self._align(request, "start")
            self._align(request, "end")
            completed = result["terminal"].get(request["video"])
            if completed:
                request["wall_seconds"] = completed["t"] - request["due"]
        for event in result["terminal"].values():
            self._align(event, "t")
        for key in ("sent_end", "drained", "stopped"):
            if key in result:
                self._align(result, key)

    def _align(self, record, field):
        record["wall_" + field] = record[field]
        record[field] = self.relative_time(record[field])
