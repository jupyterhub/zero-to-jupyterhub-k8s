#!/usr/bin/env python3
"""Compare legacy KubeSpawner 6 (escape) and KubeSpawner 7 (safe) slugs.

Run inside a Z2JH Hub pod (before or after upgrading from 3.* to 4.*) to see
which users and named servers have different slugs under KubeSpawner 7's
default ``safe`` slug scheme compared to KubeSpawner 6's ``escape`` scheme:

    cat compare_slugs.py | kubectl exec -i $(kubectl get pod -l component=hub -o name) -- python3 -

Can also be run offline against a database URL, a list of usernames, or a file:

    python3 compare_slugs.py --db-url sqlite:///jupyterhub.sqlite
    python3 compare_slugs.py --users alice alice-smith user@example.com
    python3 compare_slugs.py --file usernames.txt
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import re
import sqlite3
import string
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import quote, unquote

DEFAULT_CONFIG_PATH = "/usr/local/etc/jupyterhub/jupyterhub_config.py"
DEFAULT_SQLITE_PATHS = (
    "/srv/jupyterhub/jupyterhub.sqlite",
    "jupyterhub.sqlite",
)

# ---------------------------------------------------------------------------
# Pure-Python fallback matching KubeSpawner 7's kubespawner/slugs.py so the
# script works in Z2JH 3.* Hub pods (KubeSpawner 6) as well as offline.
# ---------------------------------------------------------------------------

_alphanum = tuple(string.ascii_lowercase + string.digits)
_alpha = tuple(string.ascii_lowercase)
_object_pattern = re.compile(r"^[a-z0-9\-]+$")
_non_alphanum_pattern = re.compile(r"[^a-z0-9]+")
_escape_slug_safe_chars = set(string.ascii_lowercase + string.digits)
_hash_length = 8

try:
    import escapism as _escapism
except ImportError:  # pragma: no cover - optional in offline environments
    _escapism = None


def _is_valid_object_name(s: str) -> bool:
    """Return True if *s* is a valid RFC 1035 Kubernetes object name."""
    return (
        bool(_object_pattern.match(s))
        and s.startswith(_alpha)
        and s.endswith(_alphanum)
        and len(s) <= 63
    )


def _is_valid_default(s: str) -> bool:
    """Return True if *s* is valid under KubeSpawner 7's default slug rules."""
    return _is_valid_object_name(s) and len(s) <= 48 and "--" not in s


def _extract_safe_name(name: str, max_length: int) -> str:
    """Extract a lowercase alphanumeric/hyphen substring up to *max_length*."""
    safe_name = _non_alphanum_pattern.sub("-", name.lower()).strip("-")
    if len(safe_name) > max_length:
        safe_name = safe_name[:max_length]
    return safe_name.rstrip("-")


def _strip_and_hash(name: str, max_length: int = 32) -> str:
    """Generate an always-safe, collision-resistant slug for *name*."""
    name_length = max_length - (_hash_length + 3)
    if name_length < 1:
        raise ValueError(f"Cannot make safe names shorter than {_hash_length + 4}")
    name_hash = hashlib.sha256(name.encode("utf-8")).hexdigest()[:_hash_length]
    safe_name = _extract_safe_name(name, name_length)
    if not safe_name.startswith(_alpha):
        safe_name = f"x-{safe_name}"[:name_length].rstrip("-")
    return f"{safe_name}---{name_hash}"


def _fallback_escape_slug(name: str) -> str:
    """KubeSpawner 6 legacy escapism-based slug."""
    if _escapism is not None:
        return _escapism.escape(
            name, safe=_escape_slug_safe_chars, escape_char="-"
        ).lower()
    return "".join(
        c
        if c in _escape_slug_safe_chars
        else "".join(f"-{b:x}" for b in c.encode("utf-8"))
        for c in name
    )


def _fallback_safe_slug(
    name: str,
    is_valid: Callable[[str], bool] = _is_valid_default,
    max_length: int | None = None,
) -> str:
    """KubeSpawner 7 safe slug fallback."""
    if (
        "--" not in name
        and is_valid(name)
        and (max_length is None or len(name) <= max_length)
    ):
        return name
    return _strip_and_hash(name, max_length=max_length or 32)


def _fallback_multi_slug(names: Sequence[str], max_length: int = 48) -> str:
    """KubeSpawner 7 multi-component slug fallback."""
    if not names:
        raise ValueError("names must not be empty")
    if all("--" not in name and _is_valid_default(name) for name in names):
        slug = "--".join(names)
        if len(slug) <= max_length:
            return slug

    hasher = hashlib.sha256()
    hasher.update(names[0].encode("utf-8"))
    for name in names[1:]:
        hasher.update(b"\x00")
        hasher.update(name.encode("utf-8"))
    slug_hash = hasher.hexdigest()[:_hash_length]

    available_chars = max_length - (_hash_length + 3) - 2 * (len(names) - 1)
    if available_chars < len(names):
        raise ValueError(f"max_length={max_length} too small for {len(names)} names")

    safe_parts = [_extract_safe_name(name, available_chars) for name in names]
    if not safe_parts[0].startswith(_alpha):
        safe_parts[0] = f"x-{safe_parts[0]}".rstrip("-")

    if sum(len(part) for part in safe_parts) > available_chars:
        # Allocate character budget across components, letting shorter parts
        # donate unused characters to longer ones.
        lengths = [len(part) for part in safe_parts]
        remaining_budget = available_chars
        remaining_indices = list(range(len(safe_parts)))
        allocated = [0] * len(safe_parts)
        while remaining_indices:
            share = max(1, remaining_budget // len(remaining_indices))
            short = [i for i in remaining_indices if lengths[i] <= share]
            if not short:
                base, extra = divmod(remaining_budget, len(remaining_indices))
                for offset, idx in enumerate(remaining_indices):
                    allocated[idx] = base + (1 if offset < extra else 0)
                break
            for idx in short:
                allocated[idx] = lengths[idx]
                remaining_budget -= lengths[idx]
            remaining_indices = [i for i in remaining_indices if i not in short]
        safe_parts = [
            part[: allocated[i]].rstrip("-") for i, part in enumerate(safe_parts)
        ]
        if not safe_parts[0].startswith(_alpha):
            safe_parts[0] = f"x-{safe_parts[0]}"[: max(1, allocated[0])].rstrip("-")

    prefix = "--".join(part for part in safe_parts if part)
    if not prefix or not prefix.startswith(_alpha):
        prefix = f"x-{prefix}".rstrip("-")
    return f"{prefix}---{slug_hash}"


try:
    from kubespawner.slugs import escape_slug, multi_slug, safe_slug

    USING_KUBESPAWNER = True
except ImportError:
    escape_slug = _fallback_escape_slug
    safe_slug = _fallback_safe_slug
    multi_slug = _fallback_multi_slug
    USING_KUBESPAWNER = False


# ---------------------------------------------------------------------------
# Comparison data structures and logic
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserSlugDiff:
    username: str
    old_slug: str
    new_slug: str

    @property
    def changed(self) -> bool:
        return self.old_slug != self.new_slug


@dataclass(frozen=True)
class NamedServerSlugDiff:
    username: str
    servername: str
    old_user_server: str
    new_user_server: str
    old_server_slug: str
    new_server_slug: str

    @property
    def user_server_changed(self) -> bool:
        return self.old_user_server != self.new_user_server

    @property
    def server_slug_changed(self) -> bool:
        return self.old_server_slug != self.new_server_slug

    @property
    def changed(self) -> bool:
        return self.user_server_changed or self.server_slug_changed


def compare_user(username: str) -> UserSlugDiff:
    """Compare legacy ``escape`` and KubeSpawner 7 ``safe`` slugs for a user."""
    return UserSlugDiff(
        username=username,
        old_slug=escape_slug(username),
        new_slug=safe_slug(username),
    )


def compare_named_server(username: str, servername: str) -> NamedServerSlugDiff:
    """Compare legacy and KubeSpawner 7 slugs for a named server."""
    old_username = escape_slug(username)
    old_server = escape_slug(servername)
    return NamedServerSlugDiff(
        username=username,
        servername=servername,
        old_user_server=f"{old_username}--{old_server}",
        new_user_server=multi_slug([username, servername]),
        old_server_slug=old_server,
        new_server_slug=safe_slug(servername),
    )


def compare_entries(
    usernames: Iterable[str],
    named_servers: Iterable[tuple[str, str]] = (),
) -> tuple[list[UserSlugDiff], list[NamedServerSlugDiff]]:
    """Compare all unique users and named servers in deterministic order."""
    seen_users: set[str] = set()
    user_diffs: list[UserSlugDiff] = []
    for username in usernames:
        if username not in seen_users:
            seen_users.add(username)
            user_diffs.append(compare_user(username))

    seen_servers: set[tuple[str, str]] = set()
    server_diffs: list[NamedServerSlugDiff] = []
    for username, servername in named_servers:
        if not servername:
            continue
        key = (username, servername)
        if key not in seen_servers:
            seen_servers.add(key)
            server_diffs.append(compare_named_server(username, servername))

    return user_diffs, server_diffs


# ---------------------------------------------------------------------------
# Database discovery and read-only querying
# ---------------------------------------------------------------------------


def resolve_db_url(
    db_url: str | None = None,
    config_path: str = DEFAULT_CONFIG_PATH,
) -> str:
    """Resolve the JupyterHub database URL.

    Checks ``--db-url`` first, then loads ``c.JupyterHub.db_url`` from the Hub's
    ``jupyterhub_config.py`` (which also sets ``PGPASSWORD`` / ``MYSQL_PWD``
    for external databases in Z2JH), and finally falls back to the default
    SQLite path.
    """
    if db_url:
        return db_url

    if config_path and os.path.exists(config_path):
        try:
            from traitlets.config.loader import PyFileConfigLoader

            # Redirect config-loading chatter (e.g. z2jh.py print statements)
            # to stderr so stdout contains only the comparison report.
            with contextlib.redirect_stdout(sys.stderr):
                cfg = PyFileConfigLoader(config_path).load_config()
            configured_url = cfg.get("JupyterHub", {}).get("db_url")
            if isinstance(configured_url, str) and configured_url:
                if (
                    configured_url == "sqlite:///jupyterhub.sqlite"
                    and not os.path.exists("jupyterhub.sqlite")
                    and os.path.exists("/srv/jupyterhub/jupyterhub.sqlite")
                ):
                    return "sqlite:////srv/jupyterhub/jupyterhub.sqlite"
                return configured_url
        except Exception as exc:  # noqa: BLE001
            print(
                f"Warning: could not load db_url from {config_path}: {exc}",
                file=sys.stderr,
            )

    for sqlite_path in DEFAULT_SQLITE_PATHS:
        if os.path.exists(sqlite_path):
            if os.path.isabs(sqlite_path):
                return f"sqlite:////{sqlite_path.lstrip('/')}"
            return f"sqlite:///{sqlite_path}"

    return "sqlite:///jupyterhub.sqlite"


def _sqlite_path_from_url(db_url: str) -> str | None:
    """Extract a filesystem path from a SQLite URL, or None for other dialects."""
    match = re.match(r"^sqlite(?:\+[^:]+)?://(.*)$", db_url.split("?", 1)[0])
    if not match:
        return None
    rest = match.group(1)
    if rest in ("", "/:memory:"):
        return ":memory:"
    if rest.startswith("//"):
        return "/" + unquote(rest[2:])
    if rest.startswith("/"):
        return unquote(rest[1:])
    return None


def _rows_to_users_and_servers(
    rows: Iterable[tuple[str, str | None]],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Split joined ``(username, servername)`` query rows into unique lists."""
    users: list[str] = []
    seen_users: set[str] = set()
    named_servers: list[tuple[str, str]] = []
    seen_servers: set[tuple[str, str]] = set()

    for username, servername in rows:
        if username not in seen_users:
            seen_users.add(username)
            users.append(username)
        if servername:
            key = (username, servername)
            if key not in seen_servers:
                seen_servers.add(key)
                named_servers.append(key)

    return users, named_servers


def _query_sqlite_readonly(db_path: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Query ``users`` and ``spawners`` from a SQLite file using stdlib sqlite3."""
    if db_path != ":memory:" and not os.path.exists(db_path):
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    if db_path == ":memory:":
        conn = sqlite3.connect(":memory:")
    else:
        quoted_path = quote(db_path, safe="/\\:")
        uri = f"file:{quoted_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)

    try:
        cur = conn.cursor()
        tables = {
            row[0]
            for row in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "users" not in tables:
            return [], []
        if "spawners" in tables:
            rows = cur.execute(
                "SELECT u.name, s.name "
                "FROM users u "
                "LEFT JOIN spawners s ON s.user_id = u.id "
                "ORDER BY u.name, s.name"
            ).fetchall()
        else:
            rows = [
                (name, None)
                for (name,) in cur.execute(
                    "SELECT name FROM users ORDER BY name"
                ).fetchall()
            ]
        return _rows_to_users_and_servers(rows)
    finally:
        conn.close()


def _query_sqlalchemy_readonly(db_url: str) -> tuple[list[str], list[tuple[str, str]]]:
    """Query ``users`` and ``spawners`` using SQLAlchemy 1.4 or 2.0 in read-only mode."""
    import sqlalchemy
    from sqlalchemy import inspect, text

    engine = sqlalchemy.create_engine(db_url)
    try:
        table_names = set(inspect(engine).get_table_names())
        if "users" not in table_names:
            return [], []
        with engine.connect() as conn:
            if "spawners" in table_names:
                result = conn.execute(
                    text(
                        "SELECT u.name, s.name "
                        "FROM users u "
                        "LEFT JOIN spawners s ON s.user_id = u.id "
                        "ORDER BY u.name, s.name"
                    )
                )
                rows = [(row[0], row[1]) for row in result.fetchall()]
            else:
                result = conn.execute(text("SELECT name FROM users ORDER BY name"))
                rows = [(row[0], None) for row in result.fetchall()]
        return _rows_to_users_and_servers(rows)
    finally:
        engine.dispose()


def load_from_database(
    db_url: str,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Load all users and named servers from a JupyterHub database."""
    sqlite_path = _sqlite_path_from_url(db_url)
    if sqlite_path is not None:
        return _query_sqlite_readonly(sqlite_path)
    return _query_sqlalchemy_readonly(db_url)


# ---------------------------------------------------------------------------
# Formatting and CLI
# ---------------------------------------------------------------------------


def _format_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Format *headers* and *rows* as a left-aligned plain-text table."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip(),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for row in rows:
        lines.append(
            "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        )
    return "\n".join(lines)


def format_report(
    user_diffs: Sequence[UserSlugDiff],
    server_diffs: Sequence[NamedServerSlugDiff] = (),
    show_all: bool = False,
) -> str:
    """Render a human-readable tabular report and summary counts."""
    sections: list[str] = []

    affected_users = [d for d in user_diffs if d.changed]
    displayed_users = list(user_diffs) if show_all else affected_users
    if displayed_users:
        title = "Users:" if show_all else "Affected users:"
        rows = [(d.username, d.old_slug, d.new_slug) for d in displayed_users]
        table = _format_table(("Username", "escape (old)", "safe (new)"), rows)
        sections.append(f"{title}\n{table}")
    else:
        sections.append("No users affected by slug scheme change.")

    affected_servers = [d for d in server_diffs if d.changed]
    displayed_servers = list(server_diffs) if show_all else affected_servers
    if displayed_servers:
        title = "Named servers:" if show_all else "Affected named servers:"
        rows = []
        for d in displayed_servers:
            label = f"{d.username}/{d.servername}"
            if show_all or d.user_server_changed:
                rows.append(
                    (label, "user_server", d.old_user_server, d.new_user_server)
                )
            if show_all or d.server_slug_changed:
                rows.append((label, "servername", d.old_server_slug, d.new_server_slug))
        table = _format_table(
            ("User/Server", "Field", "escape (old)", "safe (new)"), rows
        )
        sections.append(f"{title}\n{table}")
    elif server_diffs:
        sections.append("No named servers affected by slug scheme change.")

    unaffected_users = len(user_diffs) - len(affected_users)
    summary_lines = [
        (
            f"Users: {len(affected_users)} affected, "
            f"{unaffected_users} unaffected ({len(user_diffs)} total)"
        )
    ]
    if server_diffs:
        unaffected_servers = len(server_diffs) - len(affected_servers)
        summary_lines.append(
            f"Named servers: {len(affected_servers)} affected, "
            f"{unaffected_servers} unaffected ({len(server_diffs)} total)"
        )
    sections.append("\n".join(summary_lines))

    return "\n\n".join(sections)


def _read_users_file(path: str) -> list[str]:
    """Read usernames from *path* (one per line, skipping blank lines)."""
    if path == "-":
        lines = sys.stdin.read().splitlines()
    else:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    return [line for line in (ln.rstrip("\r\n") for ln in lines) if line]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare KubeSpawner 6 (escape) and KubeSpawner 7 (safe) slugs "
            "for JupyterHub users and named servers."
        )
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help=(
            "Database URL to query instead of loading from jupyterhub_config.py "
            "(e.g. sqlite:///jupyterhub.sqlite)."
        ),
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to jupyterhub_config.py (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--users",
        nargs="+",
        default=None,
        help="Check specific usernames directly instead of querying a database.",
    )
    parser.add_argument(
        "--file",
        default=None,
        help="Path to a file with one username per line (offline mode).",
    )
    parser.add_argument(
        "--named-server",
        action="append",
        nargs=2,
        metavar=("USER", "SERVER"),
        default=None,
        help="Check a named server (repeatable; implies offline mode unless --db-url is set).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Show unaffected entries in addition to affected ones.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    offline_mode = any(
        opt is not None for opt in (args.users, args.file, args.named_server)
    )

    if offline_mode and args.db_url is not None:
        parser.error(
            "--db-url cannot be combined with --users, --file, or --named-server"
        )

    if offline_mode:
        usernames: list[str] = []
        if args.users:
            usernames.extend(args.users)
        if args.file:
            usernames.extend(_read_users_file(args.file))
        named_servers: list[tuple[str, str]] = []
        if args.named_server:
            for user, server in args.named_server:
                named_servers.append((user, server))
                if user not in usernames:
                    usernames.append(user)
    else:
        db_url = resolve_db_url(db_url=args.db_url, config_path=args.config)
        usernames, named_servers = load_from_database(db_url)

    user_diffs, server_diffs = compare_entries(usernames, named_servers)
    print(format_report(user_diffs, server_diffs, show_all=args.all))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
