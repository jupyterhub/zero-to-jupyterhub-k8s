"""Tests for docs/source/administrator/compare_slugs.py."""

from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "docs" / "source" / "administrator" / "compare_slugs.py"
UPGRADE_DOC_PATH = (
    REPO_ROOT / "docs" / "source" / "administrator" / "upgrading" / "upgrade-3-to-4.md"
)


def _load_compare_slugs():
    spec = importlib.util.spec_from_file_location("compare_slugs", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compare_slugs = _load_compare_slugs()

try:
    from kubespawner import slugs as kubespawner_slugs
except ImportError:
    kubespawner_slugs = None


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _multi_hash(*names: str) -> str:
    return hashlib.sha256(
        b"\xff".join(name.encode("utf-8") for name in names)
    ).hexdigest()[:8]


def _create_hub_sqlite_db(
    db_path: Path,
    users: list[str],
    spawners: list[tuple[str, str]] = (),
) -> str:
    """Create a minimal SQLite DB matching JupyterHub's users/spawners schema."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(255) UNIQUE)"
        )
        conn.execute(
            "CREATE TABLE spawners ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER REFERENCES users(id), "
            "name VARCHAR(255))"
        )
        user_ids: dict[str, int] = {}
        for username in users:
            cur = conn.execute("INSERT INTO users (name) VALUES (?)", (username,))
            assert cur.lastrowid is not None
            user_ids[username] = cur.lastrowid
        for username, servername in spawners:
            conn.execute(
                "INSERT INTO spawners (user_id, name) VALUES (?, ?)",
                (user_ids[username], servername),
            )
        conn.commit()
    finally:
        conn.close()
    return f"sqlite:////{db_path.as_posix().lstrip('/')}"


# ---------------------------------------------------------------------------
# Slug diff correctness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "username",
    [
        "alice",
        "bob123",
        "a",
        "a" * 48,
    ],
)
def test_unaffected_usernames(username: str):
    diff = compare_slugs.compare_user(username)
    assert not diff.changed
    assert diff.old_slug == username
    assert diff.new_slug == username


@pytest.mark.parametrize(
    ("username", "expected_old", "expected_new"),
    [
        ("alice-smith", "alice-2dsmith", "alice-smith"),
        ("Alice", "-41lice", f"alice---{_short_hash('Alice')}"),
        (
            "user@example.com",
            "user-40example-2ecom",
            f"user-example-com---{_short_hash('user@example.com')}",
        ),
        ("a_b", "a-5fb", f"a-b---{_short_hash('a_b')}"),
        ("alice.smith", "alice-2esmith", f"alice-smith---{_short_hash('alice.smith')}"),
        ("123user", "123user", f"x-123user---{_short_hash('123user')}"),
        ("a--b", "a-2d-2db", f"a-b---{_short_hash('a--b')}"),
        ("a" * 49, "a" * 49, f"{'a' * 21}---{_short_hash('a' * 49)}"),
        ("---", "-2d-2d-2d", f"x---{_short_hash('---')}"),
    ],
)
def test_affected_usernames(username: str, expected_old: str, expected_new: str):
    diff = compare_slugs.compare_user(username)
    assert diff.changed
    assert diff.old_slug == expected_old
    assert diff.new_slug == expected_new
    assert compare_slugs._is_valid_object_name(diff.new_slug)
    assert len(diff.new_slug) <= 48


@pytest.mark.parametrize(
    ("username", "servername", "expect_server_changed"),
    [
        ("alice", "gpu", False),
        ("alice", "my-gpu", True),
        ("alice-smith", "gpu", False),
        ("alice", "My_Server", True),
        ("a" * 30, "b" * 30, False),
        ("123user", "gpu", False),
    ],
)
def test_named_server_comparisons(
    username: str,
    servername: str,
    expect_server_changed: bool,
):
    diff = compare_slugs.compare_named_server(username, servername)
    assert diff.changed is True
    assert diff.user_server_changed is True
    assert diff.server_slug_changed is expect_server_changed
    assert compare_slugs._is_valid_object_name(diff.new_user_server)
    assert len(diff.new_user_server) <= 48
    assert compare_slugs._is_valid_object_name(diff.new_server_slug)
    assert len(diff.new_server_slug) <= 48


def test_named_server_hyphen_exact_values():
    diff = compare_slugs.compare_named_server("alice", "my-gpu")
    assert diff.old_user_server == "alice--my-2dgpu"
    assert diff.new_user_server == f"alice--my-gpu---{_multi_hash('alice', 'my-gpu')}"
    assert diff.old_server_slug == "my-2dgpu"
    assert diff.new_server_slug == "my-gpu"


@pytest.mark.parametrize(
    ("username", "servername", "expected_new_user_server"),
    [
        ("alice", "gpu", f"alice--gpu---{_multi_hash('alice', 'gpu')}"),
        (
            "123user",
            "456server",
            f"x-123user--x-456server---{_multi_hash('123user', '456server')}",
        ),
        ("---", "!!!", f"x--x---{_multi_hash('---', '!!!')}"),
        (
            "a" * 30,
            "b" * 30,
            f"{'a' * 17}--{'b' * 17}---{_multi_hash('a' * 30, 'b' * 30)}",
        ),
        (
            "alice",
            "b" * 30,
            f"alice--{'b' * 17}---{_multi_hash('alice', 'b' * 30)}",
        ),
    ],
)
def test_named_server_multi_slug_exact_values(
    username: str,
    servername: str,
    expected_new_user_server: str,
):
    diff = compare_slugs.compare_named_server(username, servername)
    assert diff.new_user_server == expected_new_user_server
    assert (
        compare_slugs._fallback_multi_slug([username, servername])
        == expected_new_user_server
    )


# ---------------------------------------------------------------------------
# Parity with KubeSpawner 7 (when installed)
# ---------------------------------------------------------------------------


PARITY_USERNAMES = [
    "alice",
    "bob123",
    "alice-smith",
    "Alice",
    "user@example.com",
    "a_b",
    "alice.smith",
    "123user",
    "a--b",
    "a" * 48,
    "a" * 49,
    "---",
    "café",
]

PARITY_NAMED_SERVERS = [
    ("alice", "gpu"),
    ("alice", "my-gpu"),
    ("alice-smith", "gpu"),
    ("Alice", "My_Server"),
    ("user@example.com", "notebook-1"),
    ("123user", "456server"),
    ("---", "!!!"),
    ("a" * 30, "b" * 30),
    ("alice", "b" * 30),
]


@pytest.mark.skipif(
    kubespawner_slugs is None,
    reason="kubespawner.slugs not installed in this environment",
)
@pytest.mark.parametrize("username", PARITY_USERNAMES)
def test_fallback_parity_single_slug(username: str):
    assert compare_slugs._fallback_escape_slug(
        username
    ) == kubespawner_slugs.escape_slug(username)
    assert compare_slugs._fallback_safe_slug(username) == kubespawner_slugs.safe_slug(
        username
    )


@pytest.mark.skipif(
    kubespawner_slugs is None,
    reason="kubespawner.slugs not installed in this environment",
)
@pytest.mark.parametrize(("username", "servername"), PARITY_NAMED_SERVERS)
def test_fallback_parity_multi_slug(username: str, servername: str):
    assert compare_slugs._fallback_multi_slug(
        [username, servername]
    ) == kubespawner_slugs.multi_slug([username, servername])


# ---------------------------------------------------------------------------
# Database and CLI execution
# ---------------------------------------------------------------------------


def test_sqlite_db_cli_and_stdin_pipe(tmp_path: Path):
    db_path = tmp_path / "jupyterhub.sqlite"
    db_url = _create_hub_sqlite_db(
        db_path,
        users=[
            "alice",
            "bob123",
            "alice-smith",
            "Alice",
            "user@example.com",
            "123user",
        ],
        spawners=[
            ("alice", ""),
            ("alice", "gpu"),
            ("alice", "my-gpu"),
            ("bob123", ""),
            ("alice-smith", ""),
            ("alice-smith", "gpu"),
        ],
    )

    # Direct CLI execution with --db-url
    direct = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--db-url", db_url],
        capture_output=True,
        text=True,
        check=False,
    )
    assert direct.returncode == 0, direct.stderr

    # Stdin/pipe execution matching: cat compare_slugs.py | kubectl exec -i ... -- python3 -
    piped = subprocess.run(
        [sys.executable, "-", "--db-url", db_url],
        input=SCRIPT_PATH.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert piped.returncode == 0, piped.stderr
    assert piped.stdout == direct.stdout

    out = direct.stdout
    # Affected users and their old/new slugs appear in output
    assert "alice-smith" in out
    assert "alice-2dsmith" in out
    assert "Alice" in out
    assert "-41lice" in out
    assert "user@example.com" in out
    assert "user-40example-2ecom" in out
    assert "123user" in out
    assert f"x-123user---{_short_hash('123user')}" in out

    # Affected named servers appear in output (multi_slug always hashes user_server)
    assert "alice/gpu" in out
    assert f"alice--gpu---{_multi_hash('alice', 'gpu')}" in out
    assert "alice/my-gpu" in out
    assert "alice--my-2dgpu" in out
    assert f"alice--my-gpu---{_multi_hash('alice', 'my-gpu')}" in out
    assert "alice-smith/gpu" in out
    assert "alice-2dsmith--gpu" in out
    assert f"alice-smith--gpu---{_multi_hash('alice-smith', 'gpu')}" in out

    # Unaffected entries are excluded from the affected tables
    assert "bob123" not in out

    # Summary counts are accurate: 4 of 6 users affected, 3 of 3 named servers affected
    assert "Users: 4 affected, 2 unaffected (6 total)" in out
    assert "Named servers: 3 affected, 0 unaffected (3 total)" in out


def test_sqlite_db_zero_affected_exits_cleanly(tmp_path: Path):
    db_path = tmp_path / "clean.sqlite"
    db_url = _create_hub_sqlite_db(
        db_path,
        users=["alice", "bob123"],
        spawners=[("alice", ""), ("bob123", "")],
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--db-url", db_url],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "No users affected by slug scheme change." in result.stdout
    assert "Users: 0 affected, 2 unaffected (2 total)" in result.stdout
    assert "Named servers:" not in result.stdout


def test_offline_cli_users_and_file(tmp_path: Path):
    users_file = tmp_path / "users.txt"
    users_file.write_text("bob123\na_b\n\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--users",
            "alice",
            "alice-smith",
            "--file",
            str(users_file),
            "--named-server",
            "alice",
            "my-gpu",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "alice-smith" in result.stdout
    assert "a_b" in result.stdout
    assert "alice/my-gpu" in result.stdout
    assert "bob123" not in result.stdout
    assert "Users: 2 affected, 2 unaffected (4 total)" in result.stdout
    assert "Named servers: 1 affected, 0 unaffected (1 total)" in result.stdout


def test_upgrade_doc_literalinclude_points_to_script():
    doc_text = UPGRADE_DOC_PATH.read_text(encoding="utf-8")
    assert "{literalinclude} ../compare_slugs.py" in doc_text
    included_path = (UPGRADE_DOC_PATH.parent / "../compare_slugs.py").resolve()
    assert included_path == SCRIPT_PATH.resolve()
