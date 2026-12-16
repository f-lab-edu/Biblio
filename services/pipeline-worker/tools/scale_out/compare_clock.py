"""Put k6's fixed deadlines and local samples on one elapsed axis, preserving all wall times."""
import numpy as np


class SampleClock:
    """Use paired wall/monotonic readings and prefer direct monotonic timestamps when present."""

    def __init__(
        self,
        samples,
        anchor,
        *,
        allow_wall_rollback=False,
        anchor_offset=None,
        anchor_mono=None,
    ):
        self.wall = np.array([r["t"] for r in samples], dtype=float)
        self.mono = np.array([r["mono"] for r in samples], dtype=float)
        if not np.all(np.diff(self.mono) > 0):
            raise ValueError("Non-increasing sample clock; inspect the raw readings before use")
        self.wall_monotonic = bool(np.all(np.diff(self.wall) > 0))
        if not allow_wall_rollback and not self.wall_monotonic:
            raise ValueError("Non-increasing sample clock; inspect the raw readings before use")
        self.offset = self.wall - self.mono
        self.anchor_offset = self._resolve_anchor_offset(anchor, anchor_offset, anchor_mono)

    def _resolve_anchor_offset(self, anchor, anchor_offset, anchor_mono):
        if anchor_offset is not None:
            return float(anchor_offset)
        if anchor_mono is not None:
            return float(np.interp(anchor_mono, self.mono, self.offset))
        if self.wall_monotonic:
            return float(np.interp(anchor, self.wall, self.offset))
        raise ValueError("Wall clock rolled back; pass anchor_offset or anchor_mono to align monotonically")

    def relative_time(self, timestamp):
        if not self.wall_monotonic:
            raise ValueError(
                "Cannot invert wall timestamp after wall-clock rollback; monotonic timestamps are required"
            )
        correction = self.anchor_offset - np.interp(timestamp, self.wall, self.offset)
        return float(timestamp + correction)

    def as_wall_time(self, monotonic):
        return float(monotonic + np.interp(monotonic, self.mono, self.offset))

    def as_elapsed_time(self, monotonic):
        return float(monotonic + self.anchor_offset)

    def align_traffic(self, result, requests, *, ingress=None, preserve_due=True):
        # In rate mode, the kth due time stays on the original k6 schedule, even for late sends.
        for request in requests:
            self._align_request(request, result["terminal"], ingress=ingress, preserve_due=preserve_due)
        for event in result["terminal"].values():
            self._align_terminal(event)
        self._align_result_markers(result, requests)

    def _align_request(self, request, terminals, *, ingress, preserve_due):
        mono_start, mono_end = self._request_monotonic_bounds(request, ingress)
        raw_due = request["due"]
        request["wall_start"] = request["start"]
        request["wall_end"] = request["end"]
        if mono_start is not None and mono_end is not None:
            request["monotonic_start"] = mono_start
            request["monotonic_end"] = mono_end
            request["start"] = self.as_elapsed_time(mono_start)
            request["end"] = self.as_elapsed_time(mono_end)
        else:
            request["start"] = self.relative_time(request["start"])
            request["end"] = self.relative_time(request["end"])
        if not preserve_due:
            request["wall_due"] = raw_due
            request["due"] = request["start"]
        completed = terminals.get(request["video"])
        if completed:
            request["wall_seconds"] = completed["t"] - raw_due

    @staticmethod
    def _request_monotonic_bounds(request, ingress):
        if ingress is not None and request.get("trace") in ingress:
            observed = ingress[request["trace"]]
            return observed["start"], observed["end"]
        if "monotonic_start" in request and "monotonic_end" in request:
            return request["monotonic_start"], request["monotonic_end"]
        return None, None

    def _align_terminal(self, event):
        event["wall_t"] = event["t"]
        if "mono" in event:
            event["t"] = self.as_elapsed_time(event["mono"])
        else:
            event["t"] = self.relative_time(event["t"])

    def _align_result_markers(self, result, requests):
        for key in ("sent_end", "drained", "stopped"):
            if key not in result:
                continue
            result["wall_" + key] = result[key]
            mono_key = key + "_mono"
            if mono_key in result:
                result[key] = self.as_elapsed_time(result[mono_key])
            elif key == "sent_end" and requests and all("monotonic_end" in req for req in requests):
                result[key] = max(req["end"] for req in requests)
            else:
                result[key] = self.relative_time(result[key])
