"""Extension contracts for one diagnostic analysis or follow-up."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Literal, Protocol, Sequence

if TYPE_CHECKING:
    from .log_tools import LogArchiveTools

AgentPhase = Literal["analysis", "followup"]


@dataclass(frozen=True)
class AgentToolContext:
    config_name: str
    phase: AgentPhase
    log_tools: LogArchiveTools | None
    resources: ExitStack


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    parameters: dict
    invoke: Callable[[dict], Awaitable[str]]
    usage: str = ""

    def definition(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class SkillProvider(Protocol):
    def instructions(self, config_name: str, phase: AgentPhase) -> str | None:
        """Return already selected instructions from a trusted source."""
        ...


class ToolProvider(Protocol):
    def tools(self, context: AgentToolContext) -> Sequence[AgentTool]:
        """Register tools and synchronous resource cleanup for this turn."""
        ...
