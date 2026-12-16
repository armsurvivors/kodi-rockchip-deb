"""Logical address claim watchdog.

The kernel CEC core claims our logical addresses again by itself after every PA change (HPD cycle), but
it gives up for good when a claim poll fails with a timeout or abort: cec_config_thread_func() ->
cec_config_log_addr() returns -EINTR -> "unconfigure", and nothing retries until the next PA change.
Seen on the reComputer (2026-12-16): the TV woken by the Fire TV, HPD bouncing, a busy bus,
"cec-dw_hdmi_qp: message 44 timed out" -> PA 3.0.0.0 with no LAs, the TV's ARC request unanswered.

Also covers a partial claim (another device holds LA 5, eg. a second audio system).

Policy: with a valid PA and any wanted LA type missing, re-claim after 3 s, then 10 s, 30 s, and every
60 s; reset once everything is claimed or the PA goes away (HPD low: the kernel re-claims on the next PA).
"""

BACKOFF_S = (3, 10, 30, 60)


class ClaimWatchdog:
    def __init__(self, wanted: set[int]):
        self.wanted = set(wanted)
        self.deadline: float | None = None
        self.attempts = 0
        self.missing: set[int] = set()

    def on_state(self, pa_valid: bool, claimed_types: set[int], now: float) -> None:
        if not pa_valid:
            self._reset()
            return
        self.missing = self.wanted - claimed_types
        if not self.missing:
            self._reset()
            return
        if self.deadline is None:
            self.deadline = now + BACKOFF_S[min(self.attempts, len(BACKOFF_S) - 1)]

    def due(self, now: float) -> bool:
        if self.deadline is not None and now >= self.deadline:
            self.attempts += 1
            self.deadline = None
            return True
        return False

    def _reset(self) -> None:
        self.deadline = None
        self.attempts = 0
        self.missing = set()
