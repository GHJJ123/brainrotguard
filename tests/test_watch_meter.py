"""Unit tests for the server-side watch clock."""

from web.watch_meter import WatchMeter, MAX_CREDIT_GAP, STALE_AFTER


def _run(meter, calls, profile="p", video="vid00000001"):
    """calls: list of (now, playing). Returns the credit from each call."""
    return [meter.check_in(profile, video, playing, now) for now, playing in calls]


class TestWatchMeter:
    def test_constants(self):
        assert MAX_CREDIT_GAP == 30.0
        assert STALE_AFTER == 120.0

    def test_first_check_in_credits_nothing(self):
        assert _run(WatchMeter(), [(0, True)]) == [0]

    def test_playing_gap_is_credited(self):
        assert _run(WatchMeter(), [(0, True), (10, True)]) == [0, 10]

    def test_paused_gap_is_not_credited(self):
        assert _run(WatchMeter(), [(0, True), (4, False), (20, True), (30, True)]) == [0, 4, 0, 10]

    def test_stale_after_pause(self):
        assert _run(WatchMeter(), [(0, True), (4, False), (300, True)]) == [0, 4, 0]

    def test_long_gap_is_capped(self):
        assert _run(WatchMeter(), [(0, True), (45, True)]) == [0, 30]

    def test_gap_exactly_at_cap_is_fully_credited(self):
        assert _run(WatchMeter(), [(0, True), (30, True)]) == [0, 30]

    def test_stale_gap_credits_nothing(self):
        assert _run(WatchMeter(), [(0, True), (500, True)]) == [0, 0]

    def test_gap_exactly_at_stale_boundary_is_capped_not_dropped(self):
        assert _run(WatchMeter(), [(0, True), (120, True)]) == [0, 30]

    def test_fractions_carry_over(self):
        calls = [(0, True), (10.4, True), (20.8, True), (31.2, True)]
        assert _run(WatchMeter(), calls) == [0, 10, 10, 11]

    def test_duplicate_check_in_does_not_double_count(self):
        calls = [(0, True), (10, True), (10, True), (10, False)]
        assert _run(WatchMeter(), calls) == [0, 10, 0, 0]

    def test_clock_going_backwards_credits_nothing(self):
        assert _run(WatchMeter(), [(100, True), (90, True)]) == [0, 0]

    def test_keys_are_independent(self):
        m = WatchMeter()
        assert m.check_in("p1", "vidA0000001", True, 0) == 0
        assert m.check_in("p1", "vidB0000001", True, 5) == 0
        assert m.check_in("p2", "vidA0000001", True, 7) == 0
        assert m.check_in("p1", "vidA0000001", True, 10) == 10
        assert m.check_in("p1", "vidB0000001", True, 10) == 5
        assert m.check_in("p2", "vidA0000001", True, 10) == 3

    def test_sweep_drops_stale_entries_and_keeps_recent_ones(self):
        m = WatchMeter()
        m.check_in("p", "old00000001", True, 0)
        m.check_in("p", "new00000001", True, 0)
        m.check_in("p", "new00000001", True, 100)
        m.check_in("p", "other000001", True, 121)  # > STALE_AFTER since the first call
        assert len(m) == 2
        assert m.check_in("p", "new00000001", True, 130) == 30
