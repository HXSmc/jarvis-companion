"""Shared config: gateway port constant and bearer-token loading (per-name token files
on a box deploy, else the Secrets vault)."""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

logger = logging.getLogger(__name__)


def load_env_file(path: str | os.PathLike | None = None) -> int:
    """Load a .env file's KEY=VALUE lines into os.environ (real env wins).

    No python-dotenv dependency: the gateway needs a handful of flat keys,
    so this tiny parser (blank/# lines skipped, one pair of matching quotes
    stripped) is enough. Returns the number of keys loaded; 0 if no file.
    """
    env_path = Path(path) if path else Path(__file__).resolve().parent.parent / ".env"
    try:
        lines = env_path.read_text().splitlines()
    except OSError:
        return 0
    loaded = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)
        loaded += 1
    return loaded


# Runs before any gateway module reads its env vars (they all import this
# module first); a missing .env is fine — unset vars then fail loudly at use.
load_env_file()

PORT = 8788

DEFAULT_VAULT_PATH = "~/Desktop/ObsidianVault/Secrets/Projects.md"
SECTION_HEADING = "## Jarvis Companion"


def read_section(path: str, heading: str = SECTION_HEADING) -> dict[str, str] | None:
    """Read a `## <heading>` section's `key: value` lines from vault markdown.

    The one parser for the vault's T0.1 markdown shape (used by get_token and
    the sign-in flow). `heading` may be given with or without the `## ` prefix;
    only `## ` headings bound sections. Lines inside that are empty or `#`-
    prefixed are skipped. Duplicate `key:` lines within a section are
    FIRST-wins (the first occurrence sets the value, later ones are ignored) —
    the semantics get_token shipped with in T0.1. Returns None when the file
    is unreadable (logged); {} when the section is absent.
    """
    wanted = heading.lstrip("#").strip()
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        logger.error("read_section: vault file not readable: %s", path)
        return None

    section: dict[str, str] = {}
    in_section = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = stripped[3:].strip() == wanted
            continue
        if in_section and stripped and not stripped.startswith("#") and ":" in stripped:
            key, _, value = stripped.partition(":")
            section.setdefault(key.strip(), value.strip())  # first-wins
    return section


# box-deploy (2026-11-29 rebuild): when SECRETS_DIR exists (the box), a token with no
# explicit path is read from its own 0600 file (written by the hub), never from the vault.
# Without that dir (a Mac running main) get_token keeps the legacy vault read.
# Callers already fail closed on None.
SECRETS_DIR = "~/.config/jarvis-gateway"
SECRET_FILES = {"MINIPC_ROUTER_TOKEN": "~/.config/minipc-router/token"}

# get_token runs per request: each name's failure is logged once per process.
_box_token_logged: set[str] = set()


def _log_box_token_once(name: str, msg: str, *args) -> None:
    if name not in _box_token_logged:
        _box_token_logged.add(name)
        logger.error(msg, *args)


def get_box_token(name: str) -> str | None:
    """Read token `name` from its own file. None (fail closed) when the file is
    missing, a symlink, not a regular file, not owned by this user, or readable
    by group/other. Never logs the value."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        return None
    path = os.path.expanduser(SECRET_FILES.get(name) or os.path.join(SECRETS_DIR, name))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        _log_box_token_once(name, "get_token: token file not readable (missing or a symlink): %s", path)
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            _log_box_token_once(name, "get_token: refusing token file (want a regular 0600 file owned by this user): %s", path)
            return None
        try:
            value = f.read().strip()
        except (OSError, UnicodeDecodeError):
            _log_box_token_once(name, "get_token: token file not readable: %s", path)
            return None
    return value or None


def get_token(path: str | None = None, name: str = "token") -> str | None:
    """Read a bearer token at runtime.

    With no `path` and SECRETS_DIR present as a directory (the box), the token
    comes only from its own file (get_box_token); a missing or unsafe file is
    None, never a vault fallback. Otherwise (`path` given, or no SECRETS_DIR,
    e.g. a Mac running main) it reads the vault markdown at `path` (default
    DEFAULT_VAULT_PATH): the `## Jarvis Companion` section's `<name>: <value>`
    line (`token:` by default — the shared token; `ios_token:` for the
    phone-only token). Returns None on failure, logging which part was missing
    (file or token line) — never the value itself.
    """
    if path is None:
        if os.path.isdir(os.path.expanduser(SECRETS_DIR)):
            return get_box_token(name)
        path = DEFAULT_VAULT_PATH
    vault = os.path.expanduser(path)
    section = read_section(vault)
    if section is None:  # unreadable file — already logged by read_section
        return None
    value = section.get(name)
    if value is None:
        logger.error("get_token: no `%s:` line in the %s section of %s", name, SECTION_HEADING, vault)
        return None
    if not value:
        logger.error("get_token: `%s:` line is empty in the %s section of %s", name, SECTION_HEADING, vault)
        return None
    return value
