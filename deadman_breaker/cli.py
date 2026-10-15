"""Command line: ``python -m deadman_breaker [options] status|checkin|reset-request|reset-confirm|audit``.

Exit codes: 0 all clear / done, 1 not clear or refused, 2 usage error, 3 store or audit failure (failed closed).
``--no-create`` makes a missing state file an error (create it once with ``init``).
The options may come before or after the command; ``DEADMAN_STORE``, ``DEADMAN_AUDIT``, ``DEADMAN_WINDOW``,
``DEADMAN_THRESHOLD`` and ``DEADMAN_BREAKER_WINDOW`` supply defaults.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import __version__
from ._util import fmt_decimal, parse_duration
from .audit import AuditLog
from .breaker import BreakerCode, BreakerState, CircuitBreaker
from .errors import ResetError, StoreError
from .presence import Presence, PresenceCode
from .store import JsonFileStore

DEFAULT_STORE = "deadman.json"
DEFAULT_WINDOW = "1h"
DEFAULT_BREAKER_WINDOW = "7d"


@dataclass
class _Context:
    store: JsonFileStore
    presence: Presence
    breaker: CircuitBreaker
    audit: AuditLog
    threshold_given: bool


def _setting(args: argparse.Namespace, name: str, env: str, default: str | None) -> str | None:
    value = getattr(args, name, None)
    if value is None:
        value = os.environ.get(env)
    return default if value is None else value


def _build_context(args: argparse.Namespace) -> _Context:
    store_path = _setting(args, "store", "DEADMAN_STORE", DEFAULT_STORE) or DEFAULT_STORE
    audit_path = _setting(args, "audit", "DEADMAN_AUDIT", None) or str(Path(store_path).with_suffix(".audit.jsonl"))
    window = parse_duration(_setting(args, "window", "DEADMAN_WINDOW", DEFAULT_WINDOW) or DEFAULT_WINDOW)
    breaker_window = parse_duration(
        _setting(args, "breaker_window", "DEADMAN_BREAKER_WINDOW", DEFAULT_BREAKER_WINDOW) or DEFAULT_BREAKER_WINDOW
    )
    threshold = _setting(args, "threshold", "DEADMAN_THRESHOLD", None)
    store = JsonFileStore(store_path, create=not getattr(args, "no_create", False))
    audit = AuditLog(audit_path)
    return _Context(
        store=store,
        presence=Presence(store, window, audit=audit),
        breaker=CircuitBreaker(
            store,
            threshold if threshold is not None else 1,  # a placeholder: without --threshold nothing is evaluated
            breaker_window,
            audit=audit,
            require_distinct_people=bool(getattr(args, "distinct_people", False)),
        ),
        audit=audit,
        threshold_given=threshold is not None,
    )


def _age(value: timedelta | None) -> str:
    return "n/a" if value is None else str(value)


def _cmd_status(ctx: _Context, args: argparse.Namespace) -> int:
    presence = ctx.presence.status()
    breaker_error: str | None = None
    breaker_status = None
    verdict_ok = True
    try:
        if ctx.threshold_given:
            verdict = ctx.breaker.allowed()
            verdict_ok = verdict.ok
            if verdict.code is BreakerCode.STORE_ERROR:
                breaker_error = verdict.detail
        if breaker_error is None:
            breaker_status = ctx.breaker.status()
            verdict_ok = verdict_ok and breaker_status.state is BreakerState.CLOSED and not breaker_status.clock_behind
    except StoreError as exc:
        breaker_error = f"breaker state unavailable, failing closed: {exc}"
    store_failed = presence.code is PresenceCode.STORE_ERROR or breaker_error is not None
    clear = presence.present and verdict_ok and not store_failed

    if args.json:
        payload: dict[str, Any] = {
            "clear": clear,
            "presence": {
                "present": presence.present,
                "code": presence.code.value,
                "detail": presence.detail,
                "last_checkin": presence.last_checkin.isoformat() if presence.last_checkin else None,
                "checked_in_by": presence.checked_in_by,
                "age_seconds": presence.age.total_seconds() if presence.age is not None else None,
                "window_seconds": presence.window.total_seconds(),
            },
            "breaker": {"error": breaker_error}
            if breaker_status is None
            else {
                "state": breaker_status.state.value,
                "net": fmt_decimal(breaker_status.net),
                "loss": fmt_decimal(breaker_status.loss),
                "threshold": fmt_decimal(breaker_status.threshold) if ctx.threshold_given else None,
                "window_seconds": breaker_status.window.total_seconds(),
                "tripped_at": breaker_status.tripped_at.isoformat() if breaker_status.tripped_at else None,
                "reset_pending": breaker_status.reset_pending,
                "clock_behind": breaker_status.clock_behind,
                "trip_logged": breaker_status.trip_logged,
            },
        }
        print(json.dumps(payload, indent=2))
    else:
        label = "PRESENT" if presence.present else "ABSENT"
        print(f"presence: {label} - {presence.detail}")
        if breaker_status is None:
            print(f"breaker:  UNKNOWN - {breaker_error}")
        else:
            limit = f" of threshold {fmt_decimal(breaker_status.threshold)}" if ctx.threshold_given else ""
            extra = " (state only: pass --threshold to evaluate)" if not ctx.threshold_given else ""
            pending = "; reset requested, waiting for confirmation" if breaker_status.reset_pending else ""
            if breaker_status.clock_behind:
                pending += "; CLOCK BEHIND the latest time this store has seen"
            if not breaker_status.trip_logged:
                pending += "; trip not yet written to the audit log"
            print(
                f"breaker:  {breaker_status.state.value.upper()} - rolling loss {fmt_decimal(breaker_status.loss)}"
                f"{limit} over {breaker_status.window}{extra}{pending}"
            )
        print("verdict:  " + ("CLEAR" if clear else "NOT CLEAR (fail closed)"))
    if store_failed:
        return 3
    return 0 if clear else 1


def _cmd_checkin(ctx: _Context, args: argparse.Namespace) -> int:
    when = ctx.presence.checkin(args.by)
    print(f"checked in at {when.isoformat(timespec='seconds')} (window {ctx.presence.window})")
    return 0


def _cmd_reset_request(ctx: _Context, args: argparse.Namespace) -> int:
    try:
        request = ctx.breaker.request_reset(args.by)
    except ResetError as exc:
        print(f"refused ({exc.reason.value}): {exc}", file=sys.stderr)
        return 1
    print(f"reset code: {request.code}")
    print(f"valid until {request.expires_at.isoformat(timespec='seconds')}; give it to the person who will confirm.")
    return 0


def _cmd_reset_confirm(ctx: _Context, args: argparse.Namespace) -> int:
    try:
        ctx.breaker.confirm_reset(args.by, args.code)
    except ResetError as exc:
        print(f"refused ({exc.reason.value}): {exc}", file=sys.stderr)
        return 1
    print("breaker closed; earlier losses no longer count")
    return 0


def _cmd_init(ctx: _Context, args: argparse.Namespace) -> int:
    created = ctx.store.initialize()
    print(f"created {ctx.store.path}" if created else f"{ctx.store.path} already exists; left as it is")
    return 0


def _cmd_audit(ctx: _Context, args: argparse.Namespace) -> int:
    if args.verify:
        report = ctx.audit.verify(expect_seq=args.expect_seq, expect_hash=args.expect_hash)
        if report.error is not None:
            print(f"FAIL CLOSED: {report.error}", file=sys.stderr)
            return 3
        if report.ok:
            anchor = (
                f"; anchor: --expect-seq {report.last_seq} --expect-hash {report.last_hash}" if report.records else ""
            )
            print(f"audit log OK: {report.records} records, chain intact{anchor}")
            return 0
        print(f"audit log NOT OK: {report.records} records, {len(report.problems)} problem(s)", file=sys.stderr)
        for problem in report.problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    tail: deque[dict[str, Any]] = deque(maxlen=args.tail)
    for record in ctx.audit.read():
        tail.append(record)
    for record in tail:
        print(json.dumps(record, separators=(",", ":")))
    return 0


def _positive_int(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    group = common.add_argument_group("options (also accepted before the command)")
    suppress = argparse.SUPPRESS
    group.add_argument("--store", default=suppress, help=f"state file (env DEADMAN_STORE; default {DEFAULT_STORE})")
    group.add_argument(
        "--audit", default=suppress, help="audit log (env DEADMAN_AUDIT; default: the store name with .audit.jsonl)"
    )
    group.add_argument(
        "--window", default=suppress, help=f"check-in window (env DEADMAN_WINDOW; default {DEFAULT_WINDOW})"
    )
    group.add_argument("--threshold", default=suppress, help="breaker loss threshold (env DEADMAN_THRESHOLD)")
    group.add_argument(
        "--breaker-window",
        dest="breaker_window",
        default=suppress,
        help=f"breaker rolling window (env DEADMAN_BREAKER_WINDOW; default {DEFAULT_BREAKER_WINDOW})",
    )
    group.add_argument(
        "--no-create",
        dest="no_create",
        action="store_true",
        default=suppress,
        help="fail closed if the state file is missing instead of starting fresh (create it once with `init`)",
    )
    group.add_argument(
        "--distinct-people",
        dest="distinct_people",
        action="store_true",
        default=suppress,
        help="a reset must be confirmed by someone other than the requester",
    )

    parser = argparse.ArgumentParser(
        prog="deadman_breaker",
        description="Dead-man switch, rolling-loss breaker and spend gate: inspect and operate the shared state file.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"deadman-breaker {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    status = sub.add_parser("status", parents=[common], help="show presence and breaker state (exit 0 only if clear)")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    checkin = sub.add_parser("checkin", parents=[common], help="record that the operator is here")
    checkin.add_argument("--by", default="operator", help="who is checking in (a label; default: operator)")
    request = sub.add_parser("reset-request", parents=[common], help="step 1: ask to reset a tripped breaker")
    request.add_argument("--by", required=True, help="who is asking")
    confirm = sub.add_parser("reset-confirm", parents=[common], help="step 2: confirm with the one-time code")
    confirm.add_argument("--by", required=True, help="who is confirming")
    confirm.add_argument("--code", required=True, help="the one-time code from reset-request")
    audit = sub.add_parser("audit", parents=[common], help="show the audit log tail, or verify its hash chain")
    audit.add_argument("--tail", type=_positive_int, default=20, help="records to show (default 20)")
    audit.add_argument("--verify", action="store_true", help="check the hash chain instead of printing")
    audit.add_argument("--expect-seq", type=_positive_int, default=None, help="with --verify: the saved anchor seq")
    audit.add_argument("--expect-hash", default=None, help="with --verify: the saved anchor hash (needs --expect-seq)")
    sub.add_parser("init", parents=[common], help="create an empty state file (for use with --no-create)")
    return parser


_COMMANDS = {
    "status": _cmd_status,
    "checkin": _cmd_checkin,
    "reset-request": _cmd_reset_request,
    "reset-confirm": _cmd_reset_confirm,
    "audit": _cmd_audit,
    "init": _cmd_init,
}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        ctx = _build_context(args)
    except (ValueError, TypeError, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        return _COMMANDS[args.command](ctx, args)
    except StoreError as exc:
        print(f"FAIL CLOSED: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
