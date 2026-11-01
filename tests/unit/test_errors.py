import asyncssh
import pytest

from net_rollout.errors import AuthFailed, ConnectionDropped, ConnectTimeout, classify


class TestErrors:
    @pytest.mark.parametrize(
        "raw,kind,permanent",
        [
            (TimeoutError(), ConnectTimeout, False),
            (asyncssh.ConnectionLost("x"), ConnectionDropped, False),
            (asyncssh.PermissionDenied("x"), AuthFailed, True),
            (ConnectionRefusedError(), None, False),
        ],
    )
    def test_classify(self, raw, kind, permanent):
        err = classify(raw)
        assert err.permanent is permanent
        if kind:
            assert isinstance(err, kind)

    def test_bugs_are_not_hidden_as_network_errors(self):
        with pytest.raises(KeyError):
            classify(KeyError("x"))
