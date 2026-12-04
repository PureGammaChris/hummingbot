"""Admission control for independently published two-account snapshots."""

import asyncio
import json
import os
import stat
import time
from pathlib import Path

from .account_audit import AccountAuditCursor, audit_snapshot


MAX_SNAPSHOT_BYTES = 64 * 1024


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate account snapshot field")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _load_verified(path, expected):
    # The private producer publishes a complete JSON file by atomic rename.
    # A FIFO, device, symlink or oversized input never enters the parser.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size > MAX_SNAPSHOT_BYTES
                or _signature(before) != expected):
            raise ValueError("account snapshot changed before read")
        raw = source.read(MAX_SNAPSHOT_BYTES + 1)
        if len(raw) != before.st_size or _signature(os.fstat(source.fileno())) != expected:
            raise ValueError("account snapshot changed during read")
    return json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)


class LiveAccountGate:
    """Single-flight, bounded read-only verifier. Call on the worker event loop."""

    def __init__(self, journal_path, snapshot_path, audit_options, on_break, on_update):
        self._db = journal_path
        self._path = Path(snapshot_path)
        self._options = audit_options
        self._on_break = on_break
        self._on_update = on_update
        self._prior_valid_until = None
        self._verification_deadline = 0.0
        self._deadline_timer = None
        self._expiry_timer = None
        self._cursor = AccountAuditCursor()
        self.task = None
        self.state = "waiting"
        self.cutoff_ms = None
        self.reason = "awaiting independent account snapshot"
        self._checked = None
        self._retry_at = 0.0
        self._earliest_during_read = None
        self._closed = False

    @property
    def valid_until_ms(self):
        if self.state == "matched":
            return self.cutoff_ms + self._options["max_age_ms"]
        return None

    @property
    def may_keep_working_orders(self):
        return (self.state == "waiting" and self.task is not None and self._prior_valid_until is not None
                and time.time_ns() // 1_000_000 <= self._prior_valid_until
                and time.monotonic() < self._verification_deadline)

    def _current(self):
        try:
            info = self._path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_SNAPSHOT_BYTES:
                return _signature(info)
        except OSError:
            pass
        return None

    def observe_fill(self, trade_ms):
        if self.task is not None:
            previous = self._earliest_during_read
            self._earliest_during_read = trade_ms if previous is None else min(previous, trade_ms)
        if self.cutoff_ms is not None and trade_ms <= self.cutoff_ms and self.state != "mismatch":
            self.state = "waiting"
            self.reason = "historical execution requires cutoff recheck"
            self._prior_valid_until = None
            self._checked = None
            self._retry_at = 0.0
            self._on_update()

    def allows(self):
        if self._closed or self.state == "mismatch":
            return False
        stamp = self._current()
        if stamp is None:
            self._checked = None
            self.state = "waiting"
            self.reason = "independent account snapshot unavailable"
            self._prior_valid_until = None
            return False
        now_ms = time.time_ns() // 1_000_000
        if self._checked == stamp and self.state == "matched":
            if 0 <= now_ms - self.cutoff_ms <= self._options["max_age_ms"]:
                return True
            self.state = "waiting"
            self.reason = "independent account snapshot outside freshness window"
        if self.task is None and (self._checked != stamp or time.monotonic() >= self._retry_at):
            if self.state == "matched" and 0 <= now_ms - self.cutoff_ms <= self._options["max_age_ms"]:
                self._prior_valid_until = self.valid_until_ms
                hold_seconds = min(0.25, (self._prior_valid_until - now_ms) / 1000)
                self._verification_deadline = time.monotonic() + hold_seconds
                self._deadline_timer = asyncio.get_running_loop().call_later(hold_seconds, self._on_update)
            self.state = "waiting"
            self.reason = "checking independent account snapshot"
            self._earliest_during_read = None
            self.task = asyncio.create_task(self._check(stamp))
        return False

    def _read(self, stamp):
        statement = _load_verified(self._path, stamp)
        return audit_snapshot(self._db, statement, cursor=self._cursor, max_rows=5000,
                              now_ms=time.time_ns() // 1_000_000, **self._options)

    async def _check(self, stamp):
        try:
            audit = await asyncio.to_thread(self._read, stamp)
            if self._closed or stamp != self._current():
                return
            self._checked = stamp
            self._retry_at = time.monotonic() + 0.25
            cutoff = audit.cutoff_ms
            self.cutoff_ms = cutoff if type(cutoff) is int and cutoff >= 0 else None
            if self._earliest_during_read is not None and cutoff is not None and self._earliest_during_read <= cutoff:
                self._checked = None
                self.reason = "new execution arrived during cutoff comparison"
                return
            if audit.broken:
                self.state = "mismatch"
                self.reason = "; ".join(audit.issues)
                self._on_break(self.reason)
            elif audit.ok and cutoff is not None and 0 <= time.time_ns() // 1_000_000 - cutoff <= self._options["max_age_ms"]:
                self.state = "matched"
                self.reason = ""
                if self._expiry_timer is not None:
                    self._expiry_timer.cancel()
                seconds_left = (self.valid_until_ms + 1 - time.time_ns() // 1_000_000) / 1000
                self._expiry_timer = asyncio.get_running_loop().call_later(max(0, seconds_left), self._on_update)
            else:
                self.reason = "; ".join(audit.issues) or "awaiting fresh account evidence"
        except (OSError, ValueError, TypeError, RecursionError) as error:
            self._checked = stamp
            self._retry_at = time.monotonic() + 1
            self.reason = f"account evidence unavailable: {type(error).__name__}"
        except Exception as error:
            if self._closed:
                return
            self.state = "mismatch"
            self.reason = f"account audit failed: {type(error).__name__}"
            self._on_break(self.reason)
        finally:
            self.task = None
            retained = self._prior_valid_until is not None
            self._prior_valid_until = None
            if self._deadline_timer is not None:
                self._deadline_timer.cancel()
                self._deadline_timer = None
            if not self._closed and (retained or self._checked == stamp and self._current() == stamp):
                # A newer inode may supersede this read. Revoke the previous
                # retention window immediately instead of extending it on churn.
                self._on_update()

    def stop(self):
        self._closed = True
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
            self._expiry_timer = None
        if self._deadline_timer is not None:
            self._deadline_timer.cancel()
            self._deadline_timer = None

    async def close(self):
        self.stop()
        task = self.task
        if task is not None:
            _, pending = await asyncio.wait((task,), timeout=2)
            if pending:
                # The read-only worker owns its connection and cursor. An
                # already-running filesystem read can finish independently.
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
