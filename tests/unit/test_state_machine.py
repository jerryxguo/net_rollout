import pytest

from net_rollout.state_machine import TRANSITIONS, State, check_transition


class TestStateMachine:
    def test_illegal_move_raises(self):
        with pytest.raises(ValueError):
            check_transition(State.PENDING, State.VERIFIED)

    def test_no_shortcut_from_pending_to_applying(self):
        """The snapshot must be saved before any change."""
        assert State.APPLYING not in TRANSITIONS[State.PENDING]

    def test_skipped_is_final(self):
        assert TRANSITIONS[State.SKIPPED_COMPLIANT] == set()
