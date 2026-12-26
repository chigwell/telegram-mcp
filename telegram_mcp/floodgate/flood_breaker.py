# Copyright (c) 2026 Axisrow
#
# Vendored from https://github.com/axisrow/telethon-floodgate (MIT License)
# and modified for use in telegram-mcp. This file is distributed under the
# MIT License reproduced below; the telegram-mcp project as a whole remains
# Apache-2.0.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Per-(operation, phone) circuit breaker for Telegram calls (#1330/#1368).

Telegram publishes no numeric rate limits: ``messages.getDialogs`` does not even
list FLOOD_WAIT among its documented errors, and error 420 is defined only as
"the maximum allowed number of attempts to invoke the given method with the
given input parameters has been exceeded". There is nothing to calibrate a
proactive limit against.

So instead of guessing a rate, this reacts to the fact that Telegram is already
throttling us: once one operation has been flood-waited repeatedly on one
account, stop calling it for a while rather than keep hammering. On 2026-08-26 a
single operation (``telegram_warm_dialog_cache``) took 85 flood waits on one
account over a day and ended in a 14.8-hour ban -- every one of them logged at
INFO, so nothing stood out.

The key is (operation, phone), not the account alone: a broken warm-up on one
account must not stop message collection everywhere else.

# vendored-modification: upstream drove the state machine with pybreaker; this
port replaces it with an explicit three-state FSM (closed/open/half_open) so
telegram-mcp takes on no new dependency. Public API and semantics are unchanged
and are pinned by tests/test_floodgate_breaker.py.
"""

from __future__ import annotations

import logging
import time
from math import isfinite

from telegram_mcp.floodgate.rate_limit_gate import (
    TRANSIENT_FLOOD_WAIT_MAX_SEC,
    TelegramRateLimitedError,
)

logger = logging.getLogger(__name__)

# After this many flood waits on the same (operation, phone) the breaker opens.
# Mirrors the notifier's threshold (#553); deliberately small because each
# flood wait is itself already evidence of overuse.
DEFAULT_FLOOD_THRESHOLD = 3
# How long the operation stays blocked for that account before a single trial
# call is allowed through.
DEFAULT_COOLDOWN_SECONDS = 300.0

_CLOSED = "closed"
_OPEN = "open"
_HALF_OPEN = "half_open"


class TelegramOperationSuspendedError(TelegramRateLimitedError):
    """Raised instead of calling Telegram while the breaker is open.

    Deliberately a subclass of ``TelegramRateLimitedError``: ten call sites
    already handle "this operation is unavailable right now, move on" for the
    proactive gate, and the breaker means exactly the same thing to them. A new
    sibling type would have sailed past every one of those handlers and turned a
    protective refusal into a crashed collection pass.
    """

    def __init__(self, operation: str, phone: str, retry_after_sec: float) -> None:
        # ``category`` carries the operation so existing log lines that print it
        # stay meaningful ("Proactive %s rate limit ...").
        super().__init__(phone, operation, retry_after_sec)
        self.operation = operation


class FloodCircuitBreaker:
    """Tracks repeated flood waits per (operation, phone) and suspends the pair.

    Not thread-safe by design: like the rate-limit gate it guards, it is driven
    from a single event loop. The check/record cycle is synchronous, so no await
    can interleave between them.
    """

    def __init__(
        self,
        *,
        threshold: int = DEFAULT_FLOOD_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        time_func=None,
    ) -> None:
        # Both knobs clamped: a non-positive cooldown expires instantly and
        # turns the breaker into a no-op, defeating the point (#955).
        self._threshold = max(1, int(threshold))
        self._cooldown_seconds = max(0.1, float(cooldown_seconds))
        self._time = time_func or time.monotonic
        self._states: dict[tuple[str, str], str] = {}
        self._fails: dict[tuple[str, str], int] = {}
        self._open_until: dict[tuple[str, str], float] = {}
        # Keys whose half-open trial call has been granted but not yet resolved.
        # The trial spans an ``await`` (check -> Telegram call -> record_*), so
        # without this a second coroutine arriving mid-flight sees HALF_OPEN,
        # not OPEN, and sails past the check entirely -- the whole point of the
        # cooldown being a *single* probe (#955).
        self._probe_in_flight: set[tuple[str, str]] = set()

    def _cooldown_remaining(self, key: tuple[str, str], now: float) -> float | None:
        """Seconds left on a running suspension, else None.

        The single definition of "cooldown running": check() grants a trial
        exactly when this is None, record_flood re-arms exactly then too.
        """
        open_until = self._open_until.get(key)
        if open_until is None or now >= open_until:
            return None
        return open_until - now

    def cooldown_remaining(self, operation: str, phone: str) -> float | None:
        """Read a running suspension without claiming the next trial."""
        return self._cooldown_remaining((operation, phone), self._time())

    def check(self, operation: str, phone: str | None) -> bool:
        """Raise if this operation is suspended for this account.

        Calls with no phone are never suspended: the breaker is per-account and
        an unattributed call cannot be charged to one.

        Returns True when this very call was granted the half-open trial, so a
        caller that checks under a name other than its own tool's can resolve
        that trial itself (see ``release_trial``).
        """
        # vendored-modification: the return value and release_trial are not in
        # telethon-floodgate; callers that ignore the value are unaffected.
        if not phone:
            return False
        key = (operation, phone)
        state = self._states.get(key)
        if state is None or state == _CLOSED:
            return False
        now = self._time()
        if state == _OPEN:
            remaining = self._cooldown_remaining(key, now)
            if remaining is not None:
                raise TelegramOperationSuspendedError(operation, phone, remaining)
            # Cooldown elapsed: the upcoming real call becomes the genuine
            # trial -- claimed here, released by record_flood/record_success.
            self._states[key] = _HALF_OPEN
            self._probe_in_flight.add(key)
            return True
        # HALF_OPEN: a trial granted to someone else is still awaiting its
        # Telegram call. Until it reports back, this operation is still
        # suspended: letting everyone through would send the whole backlog at
        # an account Telegram is actively throttling.
        if key in self._probe_in_flight:
            # The probe usually resolves within seconds: a short honest hint
            # beats the flat cooldown, which would idle an agent out of a
            # suspension that is already lifting.
            raise TelegramOperationSuspendedError(
                operation, phone, min(self._cooldown_seconds, 2.0)
            )
        return False

    def record_flood(
        self,
        operation: str,
        phone: str | None,
        *,
        retry_after_sec: float | None = None,
        respect_short_wait: bool = False,
    ) -> None:
        """Count a flood wait against this (operation, phone).

        When Telegram returns an explicit blocking wait above
        ``TRANSIENT_FLOOD_WAIT_MAX_SEC``, trip immediately and hold the circuit
        open for at least ``retry_after_sec`` rather than waiting for repeated
        multi-hour errors.
        """
        if not phone:
            return
        key = (operation, phone)
        state = self._states.get(key, _CLOSED)
        now = self._time()
        wait_sec = (
            float(retry_after_sec)
            if retry_after_sec is not None and isfinite(retry_after_sec) and retry_after_sec > 0
            else None
        )
        long_wait = wait_sec is not None and wait_sec > TRANSIENT_FLOOD_WAIT_MAX_SEC
        # A transfer may surface a short wait when automatic sleeping is disabled.
        # Keep that deadline without turning it into the full breaker cooldown.
        if respect_short_wait and wait_sec is not None and not long_wait:
            self._states[key] = _OPEN
            self._open_until[key] = max(self._open_until.get(key, now), now + wait_sec)
            return
        cooldown = max(self._cooldown_seconds, wait_sec) if long_wait else self._cooldown_seconds

        if state == _HALF_OPEN:
            # The trial flooded: the breaker reopens with a fresh cooldown, so
            # the next deadline grants a fresh trial and the pair cannot wedge.
            self._states[key] = _OPEN
            self._open_until[key] = now + cooldown
            logger.warning(
                "Telegram breaker OPEN: %s on %s (half-open probe flooded again); "
                "suspending this operation for %.0fs",
                operation,
                phone,
                cooldown,
            )
            return
        fails = self._fails.get(key, 0) + 1
        self._fails[key] = fails
        # Materialize the key's state even below the threshold: record_success
        # must find it to clear the counter (upstream created the pybreaker
        # object here for the same reason).
        self._states[key] = state
        if not long_wait and fails < self._threshold:
            return
        if state != _OPEN:
            logger.warning(
                "Telegram breaker OPEN: %s on %s (%d flood waits); "
                "suspending this operation for %.0fs",
                operation,
                phone,
                fails,
                cooldown,
            )
        self._states[key] = _OPEN
        # One cooldown per trip: reports from calls already in flight when the
        # breaker opened (duplicate report paths included) land while the
        # deadline still runs and must not extend it; a flood arriving after
        # the deadline expired starts a fresh cooldown. An explicit server-side
        # long wait may still raise a shorter default cooldown to match Telegram's
        # reported deadline without re-extending an already-longer suspension.
        running = self._cooldown_remaining(key, now)
        if running is None or (long_wait and cooldown > running):
            self._open_until[key] = now + cooldown

    def record_success(self, operation: str, phone: str | None) -> None:
        """Clear accumulated flood waits after a call went through."""
        if not phone:
            return
        key = (operation, phone)
        # The trial reported back, so release the slot. This is bookkeeping
        # hygiene rather than a guard: check() re-claims the key on every grant,
        # so a leftover entry is never consulted (no test can fail on its
        # absence). Kept so the set means what its name says.
        self._probe_in_flight.discard(key)
        state = self._states.get(key)
        if state is None:
            return
        # A successful trial is the freshest evidence that the operation
        # works, so it lifts a running suspension unconditionally: a stale
        # report from a pre-open call can re-trip the breaker mid-trial (and
        # reset the fail counter), and without this the success would leave
        # the pair suspended for a full extra cooldown despite real success.
        self._open_until.pop(key, None)
        self._fails.pop(key, None)
        self._states[key] = _CLOSED
        if state in (_OPEN, _HALF_OPEN):
            logger.info(
                "Telegram breaker closed: %s on %s resumed",
                operation,
                phone,
            )

    def release_trial(self, operation: str, phone: str | None) -> None:
        """Give back a granted half-open trial that produced no verdict.

        For a trial whose call never reached Telegram or ended without an
        answer (a local rate-limit refusal, a cancellation, a dropped
        connection). Unlike record_success it does not close the breaker: the
        pair returns to OPEN with its already elapsed cooldown, so the next
        call is granted a fresh trial. No-op when no trial is in flight.
        """
        if not phone:
            return
        key = (operation, phone)
        if key not in self._probe_in_flight:
            return
        self._probe_in_flight.discard(key)
        if self._states.get(key) == _HALF_OPEN:
            self._states[key] = _OPEN

    def reset(self, operation: str | None = None, phone: str | None = None) -> None:
        """Drop breaker state (all, or one operation/phone slice)."""
        if operation is None and phone is None:
            self._states.clear()
            self._fails.clear()
            self._open_until.clear()
            self._probe_in_flight.clear()
            return
        for key in [k for k in self._states if _matches(k, operation, phone)]:
            self._states.pop(key, None)
            self._fails.pop(key, None)
            self._open_until.pop(key, None)
            self._probe_in_flight.discard(key)


def _matches(key: tuple[str, str], operation: str | None, phone: str | None) -> bool:
    return (operation is None or key[0] == operation) and (phone is None or key[1] == phone)
