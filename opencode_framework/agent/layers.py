"""Agent config layers: global-layer discovery, stubs, project layers.

Implements the layer wiring global < project for each tool: resolves
the global layer (host config file/dir, with framework stub fallback).
The project layer is materialized from the framework's project template
(see ``agent.template``) — this module holds no project-layer generation
anymore.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from opencode_framework.config import (
    get_local_config_root,
    get_local_data_home,
    get_local_home,
)

from .registry import ToolSpec


def framework_stub_reference(
    spec: ToolSpec,
    framework_repo_path: Optional[str],
) -> Optional[str]:
    """Build the .env reference to a tool's framework auth stub.

    Args:
        spec: Tool spec providing the stub location (``stub_relpath``)
        framework_repo_path: Framework repo root, when known

    Returns:
        ``${OCF_LOCAL_FRAMEWORK_PATH}``-based reference when the repo is
        known and the stub file exists, else None
    """
    return _stub_reference(spec.stub_relpath, framework_repo_path)


def framework_auth_stub_reference(
    spec: ToolSpec,
    framework_repo_path: Optional[str],
) -> Optional[str]:
    """Build the .env reference to a tool's framework auth stub.

    Uses ``auth_stub_relpath`` when the tool keeps a separate credentials
    stub (dsh), else falls back to ``stub_relpath``.

    Args:
        spec: Tool spec providing the stub location.
        framework_repo_path: Framework repo root, when known.

    Returns:
        ``${OCF_LOCAL_FRAMEWORK_PATH}``-based reference when the repo is
        known and the stub file exists, else None.
    """
    relpath = spec.auth_stub_relpath or spec.stub_relpath
    return _stub_reference(relpath, framework_repo_path)


def _stub_reference(
    relpath: Tuple[str, ...],
    framework_repo_path: Optional[str],
) -> Optional[str]:
    """Build the .env reference to one framework stub file."""
    if not framework_repo_path:
        return None
    stub = Path(framework_repo_path).joinpath("framework-config", *relpath)
    if not stub.is_file():
        return None
    joined = "/".join(("framework-config", *relpath))
    return f"${{OCF_LOCAL_FRAMEWORK_PATH}}/{joined}"


@dataclass
class GlobalLayer:
    """Resolved global layer for one tool."""

    global_found: bool
    global_path: Optional[str]
    auth_found: bool
    auth_path: Optional[str]
    stub_path: Optional[str]


def expected_global_path(
    spec: ToolSpec,
    config_root: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Path:
    """Expected host path of a tool's global config (dir or file).

    Follows the spec's base/relpath fields; injectable roots override
    the host defaults (XDG-aware) for testing.
    """
    return _global_base(spec, config_root, home).joinpath(*spec.global_config_relpath)


def expected_global_env_path(
    spec: ToolSpec,
    config_root: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Path:
    """Expected host path of a tool's global .env file.

    Follows the spec's global_config_base and global_env_relpath
    (e.g. ~/.config/opencode/.env for opencode, ~/.qwen/.env for
    qwen); injectable roots override the host defaults (XDG-aware)
    for testing.
    """
    return _global_base(spec, config_root, home).joinpath(*spec.global_env_relpath)


def expected_global_auth_path(
    spec: ToolSpec,
    data_home: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Optional[Path]:
    """Expected host path of a tool's global auth file, if it has one.

    The base directory follows ``spec.auth_base``: ``"data_home"``
    (opencode's ``auth.json`` under XDG data home) or ``"home"`` (dsh's
    ``.credentials.yaml`` under the user home, next to its settings
    file). Returns None for tools without an auth layer (qwen).
    Injectable roots override the host defaults (XDG-aware) for
    testing.
    """
    if spec.auth_relpath is None:
        return None
    if spec.auth_base == "home":
        root = home if home is not None else get_local_home()
    else:
        root = data_home if data_home is not None else get_local_data_home()
    return root.joinpath(*spec.auth_relpath)


def _global_base(
    spec: ToolSpec,
    config_root: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Path:
    """Resolve the base directory (config root or home) for a spec."""
    if spec.global_config_base == "config_root":
        return config_root if config_root is not None else get_local_config_root()
    return home if home is not None else get_local_home()


def discover_global_layer(
    spec: ToolSpec,
    config_root: Optional[Path] = None,
    data_home: Optional[Path] = None,
    home: Optional[Path] = None,
    framework_repo_path: Optional[str] = None,
) -> GlobalLayer:
    """Discover the global layer for a tool.

    Resolves the tool's global config location (dir for opencode, file
    for qwen) and, where applicable, the auth file. Paths follow the
    spec's base/relpath fields; injectable roots override the host
    defaults (XDG-aware) for testing. The framework stub fallback path
    is derived from the framework repo when known.

    Args:
        spec: tool spec providing location shape.
        config_root: override for the config root (default:
            $XDG_CONFIG_HOME or ~/.config).
        data_home: override for the data home (default: $XDG_DATA_HOME
            or ~/.local/share).
        home: override for the user home.
        framework_repo_path: framework repo root, enables stub
            fallback resolution.

    Returns:
        Resolved GlobalLayer with found flags and paths.
    """
    global_path = expected_global_path(spec, config_root=config_root, home=home)
    if spec.global_config_is_dir:
        global_found = global_path.is_dir()
    else:
        global_found = global_path.is_file()

    auth_candidate = expected_global_auth_path(spec, data_home=data_home, home=home)
    auth_found = auth_candidate is not None and auth_candidate.is_file()
    auth_path = auth_candidate if auth_found else None

    stub_path: Optional[str] = None
    if framework_repo_path:
        stub_path = str(
            Path(framework_repo_path).joinpath("framework-config", *spec.stub_relpath)
        )

    return GlobalLayer(
        global_found=global_found,
        global_path=str(global_path) if global_found else None,
        auth_found=auth_found,
        auth_path=str(auth_path) if auth_path else None,
        stub_path=stub_path,
    )
