"""Optional enterprise sovereignty (``pip install "infinitydb-ai[crypto]"``).

Importing this package never requires ``cryptography``; only constructing the
objects does. That keeps ``import infinitydb`` dependency-free.
"""
from infinitydb.crypto.sovereign import (
    AgentProvenanceSigner,
    PerEntityKMS,
    SovereignVault,
    SwarmACL,
)

__all__ = ["AgentProvenanceSigner", "PerEntityKMS", "SovereignVault", "SwarmACL"]
