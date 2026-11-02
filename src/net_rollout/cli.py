"""net_rollout seed | plan | apply | resume | rollback | status | events

Audit events are JSON lines on stdout (ship them to Splunk or ELK).
Human messages go to stderr.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

import yaml

from net_rollout.device_ssh import Session, session_for
from net_rollout.mongodb import MongoStore
from net_rollout.rollout import Options, Rollout
from net_rollout.source_of_truth import Device, Policy
from net_rollout.state_machine import NEEDS_A_PERSON, RunStatus, State

FORCE_HELP = "take the lock from a rollout that crashed; only if that process is really gone"


def _store() -> MongoStore:
    return MongoStore(
        os.environ.get("NET_ROLLOUT_MONGO_URL", "mongodb://localhost:27017"),
        os.environ.get("NET_ROLLOUT_MONGO_DB", "net_rollout"),
    )


# Each command takes only the arguments it uses; the builders below mirror the argument
# groups in `_add_read_arguments`, `_add_preflight_arguments` and `_add_change_arguments`.
# Options a command does not take keep their defaults.


def _read_options(args: argparse.Namespace) -> Options:
    """Options from the read arguments. rollback takes only these."""
    return Options(
        concurrency=args.concurrency,
        retry_attempts=args.retries + 1,  # the first try is not a retry
    )


def _preflight_options(args: argparse.Namespace) -> Options:
    """Options from the read and pre-flight arguments. plan takes only these."""
    return replace(_read_options(args), max_unreachable=args.max_unreachable)


def _change_options(args: argparse.Namespace, base: Options) -> Options:
    """`base` plus the change arguments: apply builds on pre-flight, resume on read."""
    return replace(
        base,
        canary=args.canary,
        failure_threshold=args.failure_threshold,
        confirm_minutes=args.confirm_minutes,
    )


def _rollout(store: MongoStore, options: Options) -> Rollout:
    # Credentials come from the environment, which a vault or AAP credential fills in.
    username = os.environ.get("NET_ROLLOUT_SSH_USER", "netops")
    password = os.environ.get("NET_ROLLOUT_SSH_PASSWORD")
    if not password:  # no default: a real run must never fall back to a lab password
        raise SystemExit("set NET_ROLLOUT_SSH_PASSWORD to the devices' SSH password")
    connect_timeout = float(os.environ.get("NET_ROLLOUT_CONNECT_TIMEOUT", "3"))
    command_timeout = float(os.environ.get("NET_ROLLOUT_COMMAND_TIMEOUT", "15"))

    def connect(device: Device) -> Session:
        return session_for(
            device,
            username,
            password,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
        )

    return Rollout(store, connect, options)


def _say(text: str) -> None:
    print(text, file=sys.stderr)


async def cmd_seed(args: argparse.Namespace) -> int:
    """Load the inventory and the policy from a lab scenario file."""
    scenario = yaml.safe_load(await asyncio.to_thread(Path(args.scenario).read_text))
    store = _store()
    try:
        await store.ensure_indexes()
        name_format = scenario.get("name_format", "dev-{:03d}")
        junos_every = scenario.get("junos_every", 4)
        for device_number in range(1, scenario["devices"] + 1):
            await store.upsert_device(
                Device(
                    name=name_format.format(device_number),
                    platform="junos" if device_number % junos_every == 0 else "ios",
                    host=args.lab_host,
                    port=scenario.get("start_port", 10001) + device_number - 1,
                    site=f"dc{1 + (device_number - 1) // 250}",
                )
            )
        await store.upsert_policy(
            Policy(
                id=args.policy,
                prefix_list=scenario.get("prefix_list", "PL-EDGE"),
                prefixes=tuple(scenario["target_prefixes"]),
                description="new edge routing policy",
            )
        )
    finally:
        await store.close()
    _say(f"seeded {scenario['devices']} devices and policy {args.policy}")
    return 0


async def cmd_plan(args: argparse.Namespace) -> int:
    """Pre-flight a policy and show what would change. Changes nothing."""
    store = _store()
    try:
        device_names = args.devices.split(",") if args.devices else None
        run_id = await _rollout(store, _preflight_options(args)).plan(args.policy, device_names)
        _say(f"run {run_id}")
        return await _print_status(store, run_id)
    finally:
        await store.close()


async def cmd_apply(args: argparse.Namespace) -> int:
    """Roll a policy out."""
    store = _store()
    try:
        device_names = args.devices.split(",") if args.devices else None
        options = _change_options(args, _preflight_options(args))
        run_id = await _rollout(store, options).apply(args.policy, device_names)
        _say(f"run {run_id}")
        return await _print_status(store, run_id)
    finally:
        await store.close()


async def cmd_resume(args: argparse.Namespace) -> int:
    """Continue a halted or crashed run."""
    store = _store()
    try:
        options = _change_options(args, _read_options(args))
        await _rollout(store, options).resume(
            args.run_id, retry_failed=args.retry_failed, force=args.force
        )
        return await _print_status(store, args.run_id)
    finally:
        await store.close()


async def cmd_rollback(args: argparse.Namespace) -> int:
    """Restore every changed device in a run to its snapshot."""
    store = _store()
    try:
        await _rollout(store, _read_options(args)).rollback_run(args.run_id, force=args.force)
        return await _print_status(store, args.run_id)
    finally:
        await store.close()


async def cmd_status(args: argparse.Namespace) -> int:
    """Show a run, as text or as JSON."""
    store = _store()
    try:
        run = await store.run(args.run_id)
        if not run:
            _say(f"no run {args.run_id}")
            return 2
        if args.json:
            summary = await store.summary(args.run_id)
            print(json.dumps({"run": run, "summary": summary}, default=str, indent=2))
            return 0
        return await _print_status(store, args.run_id)
    finally:
        await store.close()


async def cmd_events(args: argparse.Namespace) -> int:
    """Print the audit events of a run as JSON lines."""
    store = _store()
    try:
        for event_document in await store.events(args.run_id, args.device, args.limit):
            if (
                args.failures
                and event_document["event"] not in ("retry", "breaker_tripped", "alert")
                and not event_document.get("error")
            ):
                continue
            print(json.dumps(event_document, default=str))
        return 0
    finally:
        await store.close()


async def _print_status(store: MongoStore, run_id: str) -> int:
    run = await store.run(run_id)
    if run is None:
        _say(f"no run {run_id}")
        return 2
    device_runs = await store.get_device_runs(run_id)
    _say(f"\nrun {run['_id']}  policy {run['policy_id']}  status {run['status']}")
    if run.get("abort_reasons"):
        _say("  aborted before any change:")
        for reason in run["abort_reasons"]:
            _say(f"   - {reason}")
    if preflight := run.get("preflight"):
        _say(
            f"  pre-flight: {len(preflight['needs_change'])} need change, "
            f"{len(preflight['compliant'])} already compliant, "
            f"{len(preflight['unreachable'])} unreachable, "
            f"{len(preflight['auth_failed'])} auth failures"
        )
    if (breaker := run.get("breaker")) and breaker["tripped"]:
        _say(f"  circuit breaker: {breaker['reason']}")
    state_counts: dict[str, int] = {}
    for device_run in device_runs:
        state_counts[device_run["state"]] = state_counts.get(device_run["state"], 0) + 1
    if state_counts:
        _say(
            "  devices: "
            + ", ".join(f"{state} {count}" for state, count in sorted(state_counts.items()))
        )
    if summary := run.get("summary"):
        durations = summary["duration_ms"]
        _say(
            f"  retries {summary['retries']}, time per device p50 {durations['p50']} ms, "
            f"p95 {durations['p95']} ms"
        )
    if run["status"] == RunStatus.NEEDS_ATTENTION:
        _say("  NEEDS ATTENTION: a person must check the devices below before anything else")
    worth_showing = NEEDS_A_PERSON | {State.ROLLED_BACK, State.UNREACHABLE}
    for device_run in device_runs:
        if device_run["state"] not in worth_showing:
            continue
        last_transition = device_run["history"][-1]
        error_message = (device_run.get("error") or {}).get("message", "")
        _say(
            f"  {device_run['device']:<9} {device_run['state']:<15} {error_message} | "
            f"{last_transition['detail']}"
        )
    succeeded = run["status"] in ("COMPLETED", "PLANNED", "ROLLED_BACK")
    return 0 if succeeded else 1


def _positive_int(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {number}")
    return number


def _non_negative_int(text: str) -> int:
    number = int(text)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {number}")
    return number


def _add_read_arguments(command_parser: argparse.ArgumentParser) -> None:
    """Arguments for reading devices: every command that talks to them takes these."""
    command_parser.add_argument("--concurrency", type=int, default=20)
    command_parser.add_argument(
        "--retries", type=_non_negative_int, default=2, help="extra tries after a failed read"
    )


def _add_preflight_arguments(command_parser: argparse.ArgumentParser) -> None:
    """The pre-flight gate: only plan and apply run pre-flight."""
    command_parser.add_argument("--max-unreachable", type=int, default=0)


def _add_change_arguments(command_parser: argparse.ArgumentParser) -> None:
    """Arguments for changing devices: apply and resume. plan and rollback do not take them."""
    command_parser.add_argument("--canary", type=int, default=5)
    command_parser.add_argument("--failure-threshold", type=int, default=1)
    command_parser.add_argument("--confirm-minutes", type=_positive_int, default=2)


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run one command."""
    parser = argparse.ArgumentParser(prog="net_rollout")
    subparsers = parser.add_subparsers(dest="command", required=True)

    seed_parser = subparsers.add_parser(
        "seed", help="load inventory and policy from a lab scenario"
    )
    seed_parser.add_argument("--scenario", default="lab/scenario.yml")
    seed_parser.add_argument("--lab-host", default="127.0.0.1")
    seed_parser.add_argument("--policy", default="edge-prefixes-v2")

    plan_parser = subparsers.add_parser("plan", help="pre-flight and diff only, change nothing")
    plan_parser.add_argument("policy")
    plan_parser.add_argument("--devices", help="comma separated subset")
    _add_read_arguments(plan_parser)
    _add_preflight_arguments(plan_parser)

    apply_parser = subparsers.add_parser("apply", help="roll the policy out")
    apply_parser.add_argument("policy")
    apply_parser.add_argument("--devices", help="comma separated subset")
    _add_read_arguments(apply_parser)
    _add_preflight_arguments(apply_parser)
    _add_change_arguments(apply_parser)

    resume_parser = subparsers.add_parser("resume", help="continue a halted or crashed run")
    resume_parser.add_argument("run_id")
    resume_parser.add_argument("--retry-failed", action="store_true")
    resume_parser.add_argument("--force", action="store_true", help=FORCE_HELP)
    _add_read_arguments(resume_parser)
    _add_change_arguments(resume_parser)

    rollback_parser = subparsers.add_parser(
        "rollback", help="restore every changed device in a run"
    )
    rollback_parser.add_argument("run_id")
    rollback_parser.add_argument("--force", action="store_true", help=FORCE_HELP)
    _add_read_arguments(rollback_parser)

    status_parser = subparsers.add_parser("status", help="show a run")
    status_parser.add_argument("run_id")
    status_parser.add_argument("--json", action="store_true")

    events_parser = subparsers.add_parser("events", help="audit events of a run, as JSON lines")
    events_parser.add_argument("run_id")
    events_parser.add_argument("--device")
    events_parser.add_argument(
        "--failures", action="store_true", help="only errors, retries and alerts"
    )
    events_parser.add_argument("--limit", type=int, default=5000)

    args = parser.parse_args(argv)
    audit_log = logging.getLogger("net_rollout.audit")
    audit_log.propagate = False
    audit_handler = logging.StreamHandler(
        sys.stdout if args.command not in ("events", "status") else sys.stderr
    )
    audit_handler.setFormatter(logging.Formatter("%(message)s"))
    audit_log.addHandler(audit_handler)
    audit_log.setLevel(
        logging.INFO if os.environ.get("NET_ROLLOUT_AUDIT_STDOUT", "1") == "1" else logging.WARNING
    )
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    handlers = {
        "seed": cmd_seed,
        "plan": cmd_plan,
        "apply": cmd_apply,
        "resume": cmd_resume,
        "rollback": cmd_rollback,
        "status": cmd_status,
        "events": cmd_events,
    }
    return asyncio.run(handlers[args.command](args))


if __name__ == "__main__":
    sys.exit(main())
