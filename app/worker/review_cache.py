"""Negative history-review evidence. Never use this file as proof of success."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from uuid import uuid4

from ..shared.runtime import settings


class ReviewCache:
    """One writer, serialized by HistoryReview.lock. Keep paths and video bytes out of this file."""

    def __init__(self):
        self.path = settings()[2] / "history-review-cache.json"
        self.mismatches = {}
        self.retries = {}
        self.defer_until = 0
        try:
            data = json.loads(self.path.read_bytes())
            delay = data["defer_until"]
            if isinstance(delay, (float, int)) and math.isfinite(delay):
                self.defer_until = min(delay, time.time() + 86400)
            if isinstance(data["mismatches"], dict):
                self.mismatches = data["mismatches"]
            for key, entry in (data.get("retries") or {}).items():
                if (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], (float, int))
                        and time.time() < entry[1] <= time.time() + 21600):
                    self.retries[key] = entry
        except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError):
            pass

    @staticmethod
    def key(job, stamp):
        parts = [job["worker_id"], job["task_id"], job["output_path"], job["output_sha256"], stamp]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    def save(self):
        tmp = self.path.with_name(f".review-{uuid4().hex}.tmp")
        try:
            data = dict(mismatches=self.mismatches, retries=self.retries, defer_until=self.defer_until)
            with tmp.open("x", encoding="utf-8") as stream:
                json.dump(data, stream)
            tmp.replace(self.path)
        except OSError:
            logging.getLogger(__name__).warning("无法保存核对退避状态，未改动原回执")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
