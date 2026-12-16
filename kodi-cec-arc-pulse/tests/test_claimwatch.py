from kodi_cec_arc_pulse.claimwatch import ClaimWatchdog

PLAY, AUDIO = 3, 4


def test_nothing_claimed_on_valid_pa_backoff():
    w = ClaimWatchdog({PLAY, AUDIO})
    w.on_state(True, set(), now=0)  # kernel gave up (or is claiming: normal claims finish in < 1 s)
    assert not w.due(2.9) and w.due(3.0) and w.attempts == 1
    w.on_state(True, set(), now=4)  # re-claim failed again
    assert not w.due(13.9) and w.due(14.0)
    w.on_state(True, set(), now=15)
    assert w.due(45.0)
    for n in range(3):
        w.on_state(True, set(), now=100 + n * 100)
        assert not w.due(100 + n * 100 + 59) and w.due(100 + n * 100 + 60)


def test_claimed_resets():
    w = ClaimWatchdog({PLAY, AUDIO})
    w.on_state(True, set(), now=0)
    w.on_state(True, {PLAY, AUDIO}, now=0.4)  # normal claim finished
    assert not w.due(100) and w.attempts == 0


def test_pa_invalid_resets():
    w = ClaimWatchdog({PLAY, AUDIO})
    w.on_state(True, set(), now=0)
    w.on_state(False, set(), now=1)  # HPD low: the kernel re-claims by itself on the next PA
    assert not w.due(100)


def test_partial_claim():
    w = ClaimWatchdog({PLAY, AUDIO})
    w.on_state(True, {PLAY}, now=0)
    assert w.missing == {AUDIO} and w.due(3)
