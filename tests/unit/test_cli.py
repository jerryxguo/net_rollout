import argparse
import asyncio

import pytest

from net_rollout.cli import (
    _change_options,
    _preflight_options,
    _print_status,
    _read_options,
    _rollout,
    main,
)
from net_rollout.rollout import Options
from net_rollout.source_of_truth import Device
from net_rollout.state_machine import State
from tests.memory_store import MemoryStore


def test_a_run_that_needs_attention_shows_the_unknown_device_and_fails(capsys):
    async def go():
        store = MemoryStore()
        await store.create_run(
            {"_id": "run-1", "policy_id": "edge-v2", "status": "NEEDS_ATTENTION"}
        )
        await store.create_device_runs("run-1", [Device("dev-001", "ios", "127.0.0.1")])
        await store.transition("run-1", "dev-001", State.PENDING, State.SNAPSHOT_TAKEN)
        await store.transition("run-1", "dev-001", State.SNAPSHOT_TAKEN, State.APPLYING)
        return await _print_status(store, "run-1")

    assert asyncio.run(go()) == 1
    printed = capsys.readouterr().err
    assert "NEEDS ATTENTION" in printed
    assert "dev-001   APPLYING" in printed


def _tuning(**overrides) -> argparse.Namespace:
    values = {
        "concurrency": 20,
        "canary": 5,
        "failure_threshold": 1,
        "confirm_minutes": 2,
        "retries": 2,
        "max_unreachable": 0,
    }
    return argparse.Namespace(**{**values, **overrides})


def test_retries_counts_extra_tries_so_zero_still_reads_once():
    assert _read_options(_tuning(retries=0)).retry_attempts == 1
    assert _read_options(_tuning(retries=2)).retry_attempts == 3


def test_apply_options_take_every_argument_group():
    arguments = _tuning(concurrency=7, max_unreachable=3, canary=2, confirm_minutes=4)
    options = _change_options(arguments, _preflight_options(arguments))
    assert (options.concurrency, options.max_unreachable) == (7, 3)
    assert (options.canary, options.confirm_minutes) == (2, 4)


def test_plan_options_keep_the_change_defaults():
    plan_arguments = argparse.Namespace(concurrency=7, retries=0, max_unreachable=3)
    options = _preflight_options(plan_arguments)
    assert (options.concurrency, options.retry_attempts, options.max_unreachable) == (7, 1, 3)
    defaults = Options()
    assert (options.canary, options.failure_threshold, options.confirm_minutes) == (
        defaults.canary,
        defaults.failure_threshold,
        defaults.confirm_minutes,
    )


@pytest.mark.parametrize(
    "command,option",
    [
        (["plan", "edge-v2"], "--canary"),
        (["plan", "edge-v2"], "--failure-threshold"),
        (["plan", "edge-v2"], "--confirm-minutes"),
        (["resume", "run-1"], "--max-unreachable"),
        (["rollback", "run-1"], "--max-unreachable"),
        (["rollback", "run-1"], "--canary"),
        (["rollback", "run-1"], "--failure-threshold"),
        (["rollback", "run-1"], "--confirm-minutes"),
    ],
)
def test_commands_reject_arguments_they_do_not_use(command, option, capsys):
    with pytest.raises(SystemExit):
        main([*command, option, "3"])
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize("option,value", [("--retries", "-1"), ("--confirm-minutes", "0")])
def test_values_that_would_break_a_run_are_rejected(option, value, capsys):
    with pytest.raises(SystemExit):
        main(["apply", "edge-v2", option, value])
    assert "must be" in capsys.readouterr().err


def test_there_is_no_default_device_password(monkeypatch):
    monkeypatch.delenv("NET_ROLLOUT_SSH_PASSWORD", raising=False)
    with pytest.raises(SystemExit, match="NET_ROLLOUT_SSH_PASSWORD"):
        _rollout(MemoryStore(), Options())
