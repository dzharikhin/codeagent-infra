"""Base generator class and context definitions."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from opencode_framework.agent.registry import DEFAULT_TOOL
from opencode_framework.config import GlobalSettings


@dataclass
class GenerationContext:
    """Context for generating the active tool's config directory contents."""

    repo_root: Path
    config_dir: Path
    branch_name: str
    optional_features: List[str]
    global_settings: GlobalSettings
    port_mappings: List[str] = field(default_factory=list)
    java_build_tools: List[str] = field(default_factory=list)
    ssh_files: List[str] = field(default_factory=list)
    agent_tool: str = DEFAULT_TOOL
    docker_caps: bool = False


class FileGenerator(ABC):
    """Abstract base class for file generators."""

    @abstractmethod
    def generate(self, ctx: GenerationContext) -> None:
        """Generate file(s) in the given context.

        Args:
            ctx: Generation context with all necessary information
        """
