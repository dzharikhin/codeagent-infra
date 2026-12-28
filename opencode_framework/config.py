"""Configuration discovery and management."""

import os
import pwd
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import dotenv_values


def get_local_home() -> Path:
    """Get the local user's home directory.

    Respects the actual local user context, not the process user.
    Precedence:
    1. SUDO_USER's home if running under sudo
    2. HOME environment variable
    3. Current user's home from passwd
    """
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            pass

    home_env = os.environ.get("HOME")
    if home_env:
        return Path(home_env)

    return Path.home()


def host_npmrc_path() -> str:
    """Return the host ``~/.npmrc`` path when the file exists, else "".

    Used to populate ``OCF_NPMRC_PATH`` so the compose file can mirror the
    host npm configuration read-only into the container home.

    Returns:
        Absolute host path as a string, or "" when the file is absent.
    """
    candidate = get_local_home() / ".npmrc"
    return str(candidate) if candidate.is_file() else ""


def host_m2_settings_path(maven_installed: bool) -> str:
    """Return the host ``~/.m2/settings.xml`` path when applicable, else "".

    Used to populate ``OCF_M2_SETTINGS_PATH`` so the compose file can
    mirror the host Maven settings read-only into the container when the
    Maven feature is enabled.

    Args:
        maven_installed: Whether the Maven feature is enabled; the path
            is only reported when the feature is on.

    Returns:
        Absolute host path as a string, or "" when Maven is not
        installed or the file is absent.
    """
    if not maven_installed:
        return ""
    candidate = get_local_home() / ".m2" / "settings.xml"
    return str(candidate) if candidate.is_file() else ""


def host_gitconfig_path() -> str:
    """Return the host ``~/.gitconfig`` path when the file exists, else "".

    Used to populate ``OCF_GITCONFIG_PATH`` so the compose file can mirror
    the host git configuration (identity, aliases, ``insteadOf`` rewrites,
    ``safe.directory`` entries) read-only into the container home. The
    mirror is always on (npmrc pattern); host-only settings that cannot
    work inside the sandbox (``commit.gpgsign`` without GPG keys,
    credential-helper binaries, absolute ``[include]`` paths) are
    tolerated and fail loudly at git runtime.

    Returns:
        Absolute host path as a string, or "" when the file is absent.
    """
    candidate = get_local_home() / ".gitconfig"
    return str(candidate) if candidate.is_file() else ""


def host_ssh_dir_path(ssh_enabled: bool) -> str:
    """Return the host ``~/.ssh`` directory path when applicable, else "".

    Used to populate ``OCF_SSH_DIR_PATH`` so the compose file can mirror
    the host SSH material (keys, config, known_hosts) read-only into the
    container home when the ``ssh`` feature is enabled. Because the
    mirror target is a directory, no ``/dev/null`` fallback exists: the
    mount line is only emitted when this returns a non-empty path.

    Args:
        ssh_enabled: Whether the ssh feature is enabled; the path is
            only reported when the feature is on.

    Returns:
        Absolute host path as a string, or "" when the feature is off
        or the directory is absent.
    """
    if not ssh_enabled:
        return ""
    candidate = get_local_home() / ".ssh"
    return str(candidate) if candidate.is_dir() else ""


# Content markers identifying private key material, checked against the
# first bytes of each file. Covers OpenSSH (new format), PEM/PKCS (RSA,
# EC, DSA, PKCS#8, encrypted), PuTTY (.ppk) and the legacy encrypted
# PEM header. Anything matching is never offered as a mount candidate.
_PRIVATE_KEY_CONTENT_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----"
)
_PRIVATE_KEY_CONTENT_MARKERS = (
    "PuTTY-User-Key-File",
    "Proc-Type: 4,ENCRYPTED",
)
# Name patterns identifying key-like files even when the content cannot
# be inspected (fail-closed). ``id_*`` only matches without a ``.pub``
# suffix — public keys are always mountable. ``identity`` is the legacy
# SSH1 default key name.
_PRIVATE_KEY_NAME_SUFFIXES = (".pem", ".ppk", ".key", "_key")
_PRIVATE_KEY_NAME_PREFIXES = ("id_",)
_PRIVATE_KEY_NAME_EXACT = ("identity",)

# Read this many leading bytes when sniffing for private key markers.
_PRIVATE_KEY_SNIFF_LIMIT = 8192


def looks_like_private_key(path: Path) -> bool:
    """Report whether a file under ``~/.ssh`` is private key material.

    Combines a name check with a content sniff of the first
    ``_PRIVATE_KEY_SNIFF_LIMIT`` bytes. Fails closed: any read error
    (permissions, I/O) classifies the file as private, so unreadable
    files are never offered as mount candidates.

    Args:
        path: Candidate file path.

    Returns:
        True when the file should be treated as private key material.
    """
    name = path.name
    if not name.endswith(".pub"):
        if (
            name.startswith(_PRIVATE_KEY_NAME_PREFIXES)
            or name.endswith(_PRIVATE_KEY_NAME_SUFFIXES)
            or name in _PRIVATE_KEY_NAME_EXACT
        ):
            return True
    try:
        with open(path, "rb") as handle:
            head = handle.read(_PRIVATE_KEY_SNIFF_LIMIT)
    except OSError:
        return True
    text = head.decode("latin-1", errors="replace")
    if _PRIVATE_KEY_CONTENT_PATTERN.search(text):
        return True
    return any(marker in text for marker in _PRIVATE_KEY_CONTENT_MARKERS)


def ssh_dir_candidates() -> Tuple[List[str], List[str]]:
    """List mountable file candidates under the host ``~/.ssh`` directory.

    Walks ``~/.ssh`` recursively and classifies every regular file as
    mountable or excluded. Excluded are private key material (see
    ``_looks_like_private_key``), non-regular files (directories,
    sockets, FIFOs — e.g. ControlMaster sockets), broken symlinks and
    paths that cannot be expressed in a compose bind mount (containing
    ``:``). Paths are returned as ``/``-separated strings relative to
    ``~/.ssh``, sorted for deterministic output.

    Returns:
        Tuple of (mountable, excluded) relative path lists.
    """
    ssh_dir = get_local_home() / ".ssh"
    if not ssh_dir.is_dir():
        return [], []
    mountable: List[str] = []
    excluded: List[str] = []
    for path in sorted(ssh_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ssh_dir).as_posix()
        if ":" in rel or looks_like_private_key(path):
            excluded.append(rel)
            continue
        mountable.append(rel)
    return mountable, excluded


def get_local_config_root() -> Path:
    """Get the local config root directory for host-side operations.

    This is used for creating and discovering the host's global config.
    Respects XDG_CONFIG_HOME from the local environment.
    """
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config)

    return get_local_home() / ".config"


def framework_env_path() -> Path:
    """Path of the framework-wide env file.

    ``$XDG_CONFIG_HOME/ocframework/.env`` (default
    ``~/.config/ocframework/.env``): machine-level variables shared by
    every harness — the lowest env layer for launches and the place
    where host-side tool-source keys (``OCF_TOOLS_DIR``,
    ``OCF_<TOOL>_SOURCE``) and the machine-default agent tool
    (``OCF_AGENT_TOOL``) live.
    """
    return get_local_config_root() / "ocframework" / ".env"


def framework_env_values(
    warnings: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Read the framework-wide env file (best-effort).

    Interpolation is on: ``${VAR}`` references resolve against values
    defined earlier in the same file, then the process environment,
    then ``${VAR:-default}`` fallbacks — the same resolver semantics
    the layered loader applies after merging (see
    ``load_env_with_overrides``). A missing file is an empty dict; a
    parse failure appends a note for the caller to surface and yields
    no values (host-side resolution then falls back to the process
    environment).

    Args:
        warnings: Optional list collecting human-readable notes.

    Returns:
        The file's variables as a plain string dict.
    """
    path = framework_env_path()
    if not path.is_file():
        return {}
    try:
        parsed = dotenv_values(path, interpolate=True)
    except Exception as e:  # noqa: BLE001 - best-effort by contract
        if warnings is not None:
            warnings.append(f"Could not read framework env file {path}: {e}")
        return {}
    return {key: (value if value is not None else "") for key, value in parsed.items()}


def get_local_data_home() -> Path:
    """Get the local data home directory.

    Respects XDG_DATA_HOME from the local environment.
    """
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data)

    return get_local_home() / ".local" / "share"


@dataclass
class GlobalSettings:
    """Detected global settings for the framework."""

    framework_repo_path: Optional[str]


def discover_global_settings() -> GlobalSettings:
    """Discover global settings for the framework installation.

    Uses local user context (respects SUDO_USER, HOME env) for
    host-side paths. Does not prompt user for locations.
    """
    return GlobalSettings(
        framework_repo_path=_detect_framework_repo_path(),
    )


def _detect_framework_repo_path() -> Optional[str]:
    """Detect the framework repository path from an editable install.

    Returns a path only when the package lives at the root of a git
    clone (a ``.git`` directory next to the package). Returns None
    otherwise.

    The framework is installed via:
        pipx install -e <path-to-framework-git-clone>
    """
    package_path = Path(__file__).resolve().parent

    repo_root = package_path.parent

    if (repo_root / ".git").is_dir():
        return str(repo_root)

    return None
