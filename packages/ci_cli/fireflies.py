"""``ci fireflies``: the Fireflies users that are captured, and capture itself.

    ci fireflies users                       re-read users from Fireflies and list them
    ci fireflies include EMAIL --dataset test|production [--revoke]
    ci fireflies on | off                    whether Fireflies is an enabled source
    ci fireflies capture --hours N | --since YYYY-MM-DD [--until YYYY-MM-DD]

Captured meetings are stored but not yet processed or searchable.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

from ci_cli import backends
from ci_core.db import AppRole, Connection, connect
from ci_core.operator import OperatorError
from ci_core.settings import load_settings
from ci_fireflies import scope
from ci_fireflies.capture import capture_window


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    actions = sub.add_parser("fireflies", help="Fireflies meetings: users in scope, capture")
    action = actions.add_subparsers(dest="action", required=True)
    action.add_parser("users", help="re-read users from Fireflies and list them")
    include = action.add_parser("include", help="approve a Fireflies user for a dataset")
    include.add_argument("email")
    include.add_argument("--dataset", choices=("test", "production"), required=True)
    include.add_argument("--revoke", action="store_true")
    include.add_argument("--confirm-production", action="store_true")
    action.add_parser("on", help="make Fireflies an enabled source")
    action.add_parser("off", help="stop capturing Fireflies")
    capture = action.add_parser("capture", help="store in-scope meetings of a period")
    capture.add_argument("--hours", type=float)
    capture.add_argument("--since", help="YYYY-MM-DD (UTC)")
    capture.add_argument("--until", help="YYYY-MM-DD (UTC), exclusive")


def _day(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)


def _window(args: argparse.Namespace, now: datetime) -> tuple[datetime, datetime]:
    if (args.hours is None) == (args.since is None):
        raise ValueError("give --hours or --since")
    if args.hours is not None:
        if args.until or args.hours <= 0:
            raise ValueError("--hours must be more than 0 and is not used with --until")
        return now - timedelta(hours=args.hours), now
    return _day(args.since), _day(args.until) if args.until else now


def _role_connect(role: AppRole | None) -> Connection:
    return connect(role=role)


def _print_users(conn: Connection) -> None:
    for u in scope.list_users(conn):
        approvals = ",".join(
            name
            for name, on in (("test", u["test_approved"]), ("production", u["production_approved"]))
            if on
        )
        flags = "  EXCLUDED" if u["excluded"] else ""
        print(f"{u['email']:<45} {u['scope_state']:<18} approved: {approvals or '-'}{flags}")


def run(args: argparse.Namespace) -> None:
    settings = load_settings()
    if args.action == "capture":
        since, until = _window(args, datetime.now(UTC))
        counts = capture_window(
            _role_connect, backends.fireflies_client(settings), since=since, until=until
        )
        print(", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing listed")
        print("stored meetings are not processed or searchable yet")
        return
    with connect() as conn:
        if args.action == "users":
            account = scope.ensure_account(conn, settings.fireflies_account_ref)
            scope.sync_users(conn, backends.fireflies_client(settings), account, args.actor)
        elif args.action == "include":
            if args.dataset == "production" and not args.confirm_production:
                raise OperatorError("production changes need --confirm-production")
            scope.approve_user(conn, args.email, args.dataset, args.actor, revoke=args.revoke)
        else:
            providers = scope.set_enabled(conn, args.actor, enabled=args.action == "on")
            print(f"enabled sources: {', '.join(providers) or 'none'}")
        _print_users(conn)
