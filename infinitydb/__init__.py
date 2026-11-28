"""InfinityDB agent memory engine."""

from infinitydb.core.engine import InfinityDB, Memory
from infinitydb.memory import AgentMemory

# Keep in step with pyproject.toml; `infinitydb --version` and the MCP
# handshake both report it, so a stale value is visible to a host.
__version__ = "1.6.0"

__all__ = ["InfinityDB", "Memory", "AgentMemory", "__version__"]
