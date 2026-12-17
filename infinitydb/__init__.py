"""InfinityDB agent memory engine."""

from infinitydb.core.engine import InfinityDB, Memory
from infinitydb.memory import AgentMemory
from infinitydb.rust_engine import RustEngineError, RustInfinityDB

# Keep in step with pyproject.toml; `infinitydb --version` and the MCP
# handshake both report it, so a stale value is visible to a host.
__version__ = "1.7.0"

__all__ = [
    "AgentMemory",
    "InfinityDB",
    "Memory",
    "RustEngineError",
    "RustInfinityDB",
    "__version__",
]
