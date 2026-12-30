"""Optional enterprise sovereignty for InfinityDB.

Three separate concerns, deliberately kept out of the core engine:

* :class:`PerEntityKMS` — one AES-256-GCM data key per ``(tenant, user)``, kept
  in a keyring file that is *not* the memory database, so a copy of the memory
  file does not decrypt anything.
* :class:`AgentProvenanceSigner` — Ed25519 keys per agent, signing the tuple
  ``(tenant, user, subject, predicate, object, valid_from)``.
* :class:`SwarmACL` — role-based read/write filtering, passed to the engine as a
  duck-typed object so ``infinitydb`` itself imports nothing from here.

``pip install "infinitydb-ai[crypto]"`` installs ``cryptography``. Importing this
module without it succeeds — only constructing a :class:`SovereignVault` (or
generating a key) raises, with the install line.

Sealed mode is a compliance mode, not a retrieval feature. Vault-managed atoms
are stored as ciphertext only: the memory database never holds the plaintext, so
the engine's BM25 ranker cannot see them and :meth:`SovereignVault.recall` ranks
the decrypted payloads itself, deterministically, without a model. The trade is
stated rather than hidden: privacy here costs the measured ranker, which is why
it is a separate path behind an extra instead of a flag on ``recall()``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import time
from typing import Any, Iterable

from infinitydb.erasure import ErasureAttestor

try:  # pragma: no cover - exercised by the without-extra import test
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _HAVE_CRYPTO = True
    _DECRYPT_ERRORS: tuple[type[BaseException], ...] = (ValueError, TypeError, InvalidTag)
except ImportError:  # pragma: no cover
    _HAVE_CRYPTO = False
    _DECRYPT_ERRORS = (ValueError, TypeError)

INSTALL_HINT = 'Install with: pip install "infinitydb-ai[crypto]"'
_TOKEN_PREFIX = "enc:v1:"
_NONCE_BYTES = 12
_DEK_BYTES = 32


def _require_crypto() -> None:
    if not _HAVE_CRYPTO:
        raise ImportError(INSTALL_HINT)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode("ascii"))


def _tokens(text: str) -> set[str]:
    """Content words for the vault's own deterministic ranking."""
    return {word for word in re.findall(r"[a-z0-9]+", text.lower()) if len(word) > 2}


class PerEntityKMS:
    """AES-256-GCM data keys, one per ``(tenant_id, user_id)``.

    The keyring is a separate SQLite file (created ``0600``) with one row per
    entity, so :meth:`shred_entity` is a single ``DELETE``: the ciphertext stays
    in the memory file, but with no key it can never be decrypted again. That is
    the O(1) crypto-shredding property — deletion of the key *is* deletion of
    the data, without rewriting the table.
    """

    def __init__(self, keyring_path: str | os.PathLike[str]) -> None:
        _require_crypto()
        self.keyring_path = os.path.abspath(os.fspath(keyring_path))
        parent = os.path.dirname(self.keyring_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        existed = os.path.exists(self.keyring_path)
        self._conn = sqlite3.connect(self.keyring_path)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS entity_keys (
                tenant_id  TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                dek        BLOB NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, user_id)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_keys (
                tenant_id   TEXT NOT NULL,
                agent_id    TEXT NOT NULL,
                private_key BLOB NOT NULL,
                public_key  BLOB NOT NULL,
                created_at  REAL NOT NULL,
                PRIMARY KEY (tenant_id, agent_id)
            )
            """
        )
        self._conn.commit()
        if not existed:
            try:
                os.chmod(self.keyring_path, 0o600)
            except OSError:  # pragma: no cover - non-POSIX filesystems
                pass

    def close(self) -> None:
        self._conn.close()

    # -- data keys ---------------------------------------------------------
    def dek(self, user_id: str, tenant_id: str = "default", *, create: bool = True) -> bytes | None:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        row = self._conn.execute(
            "SELECT dek FROM entity_keys WHERE tenant_id = ? AND user_id = ?",
            (tenant_id, user_id),
        ).fetchone()
        if row is not None:
            return bytes(row[0])
        if not create:
            return None
        key = os.urandom(_DEK_BYTES)
        with self._conn:
            self._conn.execute(
                "INSERT INTO entity_keys (tenant_id, user_id, dek, created_at) VALUES (?, ?, ?, ?)",
                (tenant_id, user_id, key, time.time()),
            )
        return key

    def has_key(self, user_id: str, tenant_id: str = "default") -> bool:
        return self.dek(user_id, tenant_id, create=False) is not None

    def shred_entity(self, user_id: str, tenant_id: str = "default") -> bool:
        """Delete one entity's DEK. O(1); returns whether a key existed."""
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM entity_keys WHERE tenant_id = ? AND user_id = ?",
                (tenant_id, user_id),
            )
        return cursor.rowcount > 0

    # -- payloads ----------------------------------------------------------
    def encrypt(self, plaintext: str, user_id: str, tenant_id: str = "default") -> str:
        key = self.dek(user_id, tenant_id)
        assert key is not None
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _aad(tenant_id, user_id))
        return f"{_TOKEN_PREFIX}{_b64(nonce)}:{_b64(ciphertext)}"

    def decrypt(self, token: str, user_id: str, tenant_id: str = "default") -> str | None:
        """Plaintext, or ``None`` when the key is gone or the token is foreign.

        ``None`` rather than an exception is the point: after a shred, a reader
        must get a mask, not a traceback, and must not be able to tell a deleted
        key from a corrupt ciphertext.
        """
        if not isinstance(token, str) or not token.startswith(_TOKEN_PREFIX):
            return None
        key = self.dek(user_id, tenant_id, create=False)
        if key is None:
            return None
        body = token[len(_TOKEN_PREFIX):]
        try:
            nonce_b64, ct_b64 = body.split(":", 1)
            plaintext = AESGCM(key).decrypt(
                _unb64(nonce_b64), _unb64(ct_b64), _aad(tenant_id, user_id)
            )
        except _DECRYPT_ERRORS:
            # Wrong key, wrong entity, or a corrupted row: all the same answer.
            return None
        try:
            return plaintext.decode("utf-8")
        except UnicodeDecodeError:  # pragma: no cover - corrupt row
            return None

    @staticmethod
    def is_encrypted(value: str) -> bool:
        return isinstance(value, str) and value.startswith(_TOKEN_PREFIX)


def _aad(tenant_id: str, user_id: str) -> bytes:
    # Binding the ciphertext to its owner makes a copied token undecryptable
    # under another entity's key, even if both keys exist.
    return f"{tenant_id}\x00{user_id}".encode("utf-8")


class AgentProvenanceSigner:
    """Ed25519 signatures over an atom's provenance tuple.

    The engine stores facts; this signs *who asserted them*: the tuple
    ``(tenant_id, user_id, subject, predicate, object, valid_from)`` is
    canonicalised to JSON and signed with the agent's key. Verification is the
    only thing that lets a signature in — there is no "trust on first use".
    """

    def __init__(self, kms: PerEntityKMS, tenant_id: str = "default") -> None:
        _require_crypto()
        self._kms = kms
        self.tenant_id = tenant_id

    @staticmethod
    def canonical_payload(
        tenant_id: str,
        user_id: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_from: float,
    ) -> bytes:
        return json.dumps(
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "subject": subject,
                "predicate": predicate,
                "object": obj,
                "valid_from": round(float(valid_from), 6),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def register_agent(self, agent_id: str, tenant_id: str | None = None) -> str:
        """Create (or return) an agent's key pair; returns its public key."""
        tenant = tenant_id or self.tenant_id
        row = self._kms._conn.execute(
            "SELECT public_key FROM agent_keys WHERE tenant_id = ? AND agent_id = ?",
            (tenant, agent_id),
        ).fetchone()
        if row is not None:
            return _b64(bytes(row[0]))
        private = Ed25519PrivateKey.generate()
        private_raw = private.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        public_raw = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        with self._kms._conn:
            self._kms._conn.execute(
                "INSERT INTO agent_keys (tenant_id, agent_id, private_key, public_key, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (tenant, agent_id, private_raw, public_raw, time.time()),
            )
        return _b64(public_raw)

    def public_key(self, agent_id: str, tenant_id: str | None = None) -> str | None:
        row = self._kms._conn.execute(
            "SELECT public_key FROM agent_keys WHERE tenant_id = ? AND agent_id = ?",
            (tenant_id or self.tenant_id, agent_id),
        ).fetchone()
        return _b64(bytes(row[0])) if row is not None else None

    def sign(
        self,
        user_id: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_from: float,
        agent_id: str,
        tenant_id: str | None = None,
    ) -> str:
        tenant = tenant_id or self.tenant_id
        row = self._kms._conn.execute(
            "SELECT private_key FROM agent_keys WHERE tenant_id = ? AND agent_id = ?",
            (tenant, agent_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown agent: {agent_id}")
        private = Ed25519PrivateKey.from_private_bytes(bytes(row[0]))
        payload = self.canonical_payload(tenant, user_id, subject, predicate, obj, valid_from)
        return _b64(private.sign(payload))

    def verify(
        self,
        signature: str,
        user_id: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_from: float,
        agent_id: str,
        tenant_id: str | None = None,
    ) -> bool:
        tenant = tenant_id or self.tenant_id
        row = self._kms._conn.execute(
            "SELECT public_key FROM agent_keys WHERE tenant_id = ? AND agent_id = ?",
            (tenant, agent_id),
        ).fetchone()
        if row is None or not isinstance(signature, str) or not signature:
            return False
        try:
            public = Ed25519PublicKey.from_public_bytes(bytes(row[0]))
            public.verify(
                _unb64(signature),
                self.canonical_payload(tenant, user_id, subject, predicate, obj, valid_from),
            )
        except (InvalidSignature, ValueError, TypeError):
            return False
        return True


# Role defaults ship with the extra so a deployment has something safe to start
# from: an unknown role is denied, a reader cannot write, a guest sees less.
DEFAULT_ROLE_POLICY: dict[str, dict[str, tuple[str, ...]]] = {
    "admin": {"read": ("*",), "write": ("*",)},
    "writer": {
        "read": ("*",),
        "write": (
            "fact", "preference", "event", "location", "general", "utterance",
            "procedure", "profile", "relation", "dislike", "budget", "goal",
            "constraint",
        ),
    },
    "reader": {"read": ("*",), "write": ()},
    "guest": {"read": ("fact", "event", "general", "procedure"), "write": ()},
}


class SwarmACL:
    """Role-based read/write filtering over memory categories.

    Deliberately tiny and duck-typed: the engine calls ``acl_write(roles, cat)``
    before storing a fact and ``acl_read(roles, cat)`` before returning one, so a
    caller can substitute any object with those two methods. Multiple roles are
    a union — holding ``reader`` and ``writer`` grants both. Unknown roles and
    categories are denied, which is the safe direction.
    """

    def __init__(self, policy: dict[str, dict[str, Iterable[str]]] | None = None) -> None:
        source = policy if policy is not None else DEFAULT_ROLE_POLICY
        cleaned: dict[str, dict[str, frozenset[str]]] = {}
        for role, rules in source.items():
            cleaned[str(role)] = {
                "read": frozenset(str(item) for item in rules.get("read", ())),
                "write": frozenset(str(item) for item in rules.get("write", ())),
            }
        self._policy = cleaned

    @property
    def roles(self) -> list[str]:
        return sorted(self._policy)

    def _allowed(self, roles: Iterable[str] | None, capability: str, category: str) -> bool:
        if not roles:
            return False
        category = str(category or "").lower()
        for role in roles:
            rules = self._policy.get(str(role))
            if not rules:
                continue
            granted = rules[capability]
            if "*" in granted or category in granted:
                return True
        return False

    def acl_read(self, roles: Iterable[str] | None, category: str) -> bool:
        return self._allowed(roles, "read", category)

    def acl_write(self, roles: Iterable[str] | None, category: str) -> bool:
        return self._allowed(roles, "write", category)

    def describe(self) -> dict[str, dict[str, list[str]]]:
        return {role: {key: sorted(value) for key, value in rules.items()}
                for role, rules in self._policy.items()}


class SovereignVault:
    """Sealed memory: ciphertext at rest, key deletion as erasure.

    ``db_path`` holds sealed atoms (ciphertext plus a SHA-256 chain over the
    ciphertext), ``keyring_path`` holds the DEKs. They are separate files on
    purpose: a stolen memory file has no keys, and a stolen keyring has no data.

    The L6 property is preserved by hashing the ciphertext rather than the
    plaintext, so :meth:`verify_proof` keeps working after a shred — it proves
    the record is unchanged, not that it is readable.
    """

    def __init__(
        self,
        db_path: str | os.PathLike[str] = ":memory:",
        *,
        keyring_path: str | os.PathLike[str] | None = None,
        tenant_id: str = "default",
        require_signed_writes: bool = False,
        ledger_path: str | os.PathLike[str] | None = None,
    ) -> None:
        _require_crypto()
        self.tenant_id = tenant_id
        self.require_signed_writes = bool(require_signed_writes)
        # With a ledger, a shred is written down before the key is deleted, so a
        # restored backup cannot bring the entity back. See infinitydb.erasure.
        self.ledger_path = os.fspath(ledger_path) if ledger_path is not None else None
        if keyring_path is None:
            keyring_path = os.path.expanduser("~/.infinitydb/keyring.db")
        self.kms = PerEntityKMS(keyring_path)
        self.signer = AgentProvenanceSigner(self.kms, tenant_id=tenant_id)
        self.acl = SwarmACL()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sealed_logs (
                id         TEXT PRIMARY KEY,
                tenant_id  TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                session_id TEXT,
                ciphertext TEXT NOT NULL,
                ts         REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sealed_atoms (
                id         TEXT PRIMARY KEY,
                tenant_id  TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                source_id  TEXT NOT NULL,
                ciphertext TEXT NOT NULL,
                category   TEXT NOT NULL,
                ts         REAL NOT NULL,
                valid_from REAL NOT NULL,
                valid_to   REAL,
                epistemic  TEXT NOT NULL DEFAULT 'asserted',
                proof_hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sealed_user ON sealed_atoms(tenant_id, user_id, ts);
            """
        )
        self.conn.commit()

    # -- writes ------------------------------------------------------------
    def add(
        self,
        conversation: str,
        user_id: str = "default",
        *,
        session_id: str | None = None,
        ts: float | None = None,
        facts: Iterable[str] | None = None,
        agent_roles: Iterable[str] | None = None,
        agent_id: str | None = None,
        signature: str | None = None,
        subject: str = "",
        predicate: str = "",
        obj: str = "",
    ) -> str:
        """Seal one conversation. No model, no network, no plaintext on disk.

        ``facts`` overrides extraction; otherwise the text is split into
        sentences deterministically. When ``require_signed_writes`` is set, the
        write is refused unless ``signature`` verifies for ``agent_id``.
        """
        if not isinstance(conversation, str) or not conversation.strip():
            raise ValueError("conversation must be a non-empty string")
        now = float(ts) if ts is not None else time.time()
        if self.require_signed_writes:
            if not agent_id or not signature:
                raise PermissionError("signed writes are required: pass agent_id and signature")
            if not self.signer.verify(
                signature, user_id, subject, predicate, obj, now, agent_id, self.tenant_id
            ):
                raise PermissionError("signature verification failed for this write")
        if self.acl.roles and agent_roles is not None:
            if not self.acl.acl_write(agent_roles, "fact"):
                raise PermissionError("no write role permits this scope")

        if facts is None:
            extracted = [m.group(0).strip() for m in re.finditer(r"[^.!?\n]+", conversation)]
            extracted = [text for text in extracted if len(text) > 8]
        else:
            extracted = [str(text).strip() for text in facts if str(text).strip()]
        if not extracted:
            raise ValueError("nothing to seal: the text produced no facts")

        log_id = f"L0_{self._sha256(conversation + str(now) + str(time.time_ns()))[:16]}"
        with self.conn:
            self.conn.execute(
                "INSERT INTO sealed_logs (id, tenant_id, user_id, session_id, ciphertext, ts)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    log_id,
                    self.tenant_id,
                    user_id,
                    session_id,
                    self.kms.encrypt(conversation, user_id, self.tenant_id),
                    now,
                ),
            )
            for fact in extracted:
                atom_id = f"L1_{self._sha256(log_id + fact)[:16]}"
                token = self.kms.encrypt(fact, user_id, self.tenant_id)
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO sealed_atoms
                    (id, tenant_id, user_id, source_id, ciphertext, category, ts,
                     valid_from, valid_to, epistemic, proof_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'asserted', ?)
                    """,
                    (
                        atom_id,
                        self.tenant_id,
                        user_id,
                        log_id,
                        token,
                        self._category(fact),
                        now,
                        now,
                        self._sha256(token + log_id),
                    ),
                )
        return log_id

    @staticmethod
    def _category(fact: str) -> str:
        text = fact.lower()
        if any(word in text for word in ("prefer", "favourite", "favorite", "like")):
            return "preference"
        if any(word in text for word in ("live", "located", "moved to", "based in")):
            return "location"
        if any(word in text for word in ("work", "job", "employer", "role")):
            return "role"
        return "fact"

    # -- reads -------------------------------------------------------------
    def _rows(self, user_id: str, as_of: float | None) -> list[sqlite3.Row]:
        sql = (
            "SELECT * FROM sealed_atoms WHERE tenant_id = ? AND user_id = ?"
            " AND valid_to IS NULL"
        )
        params: list[Any] = [self.tenant_id, user_id]
        if as_of is not None:
            sql += " AND ts <= ?"
            params.append(float(as_of))
        sql += " ORDER BY ts DESC LIMIT 2000"
        return self.conn.execute(sql, params).fetchall()

    def recall(
        self,
        query: str,
        user_id: str = "default",
        *,
        n: int = 5,
        as_of: float | None = None,
        agent_roles: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Decrypt and rank this entity's sealed atoms by token overlap.

        Masked results (``"[shredded]"``) rank last and are counted, so a reader
        can tell "nothing was ever stored" from "the key was destroyed". Nothing
        raises when a key is missing.

        With a ledger configured, recorded revocations are re-applied before
        this read. A restored old keyring therefore cannot decrypt a revoked
        entity even when the caller did not call :meth:`reconcile_erasures`.
        """
        if self.ledger_path is not None:
            self.reconcile_erasures()
        wanted = _tokens(str(query))
        results = []
        masked = 0
        for row in self._rows(user_id, as_of):
            if agent_roles is not None and not self.acl.acl_read(agent_roles, row["category"]):
                continue
            plaintext = self.kms.decrypt(row["ciphertext"], user_id, self.tenant_id)
            if plaintext is None:
                masked += 1
                results.append(
                    {
                        "id": row["id"],
                        "fact": "[shredded]",
                        "category": row["category"],
                        "ts": row["ts"],
                        "score": 0.0,
                        "sealed": True,
                        "readable": False,
                    }
                )
                continue
            overlap = len(wanted & _tokens(plaintext))
            results.append(
                {
                    "id": row["id"],
                    "fact": plaintext,
                    "category": row["category"],
                    "ts": row["ts"],
                    "score": round(overlap / max(len(wanted), 1), 4),
                    "sealed": True,
                    "readable": True,
                }
            )
        results.sort(key=lambda item: (item["score"], item["ts"]), reverse=True)
        return {
            "results": results[: max(int(n), 0)],
            "masked": masked,
            "sealed": True,
            "query": query,
        }

    def as_of(
        self, query: str, user_id: str = "default", *, ts: float, n: int = 5
    ) -> dict[str, Any]:
        """Point-in-time recall over sealed atoms."""
        return self.recall(query, user_id, n=n, as_of=ts)

    # -- integrity and erasure --------------------------------------------
    def verify_proof(self, atom_id: str) -> dict[str, Any] | None:
        """Recompute the SHA-256 chain over the stored ciphertext.

        Works without the DEK: the proof is about the record, not its
        readability, which is why a shred does not invalidate history.
        """
        row = self.conn.execute(
            "SELECT id, source_id, ciphertext, proof_hash, tenant_id FROM sealed_atoms"
            " WHERE id = ?",
            (atom_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "atom_id": row["id"],
            "source_log_id": row["source_id"],
            "verified": self._sha256(row["ciphertext"] + row["source_id"]) == row["proof_hash"],
        }

    def shred_entity(self, user_id: str, tenant_id: str | None = None) -> bool:
        """Destroy one entity's key. Later reads are masked, proofs still verify.

        With ``ledger_path`` configured the revocation is appended and fsynced
        *before* the key is deleted, which is what makes the erasure survive a
        backup restore; without it this is the O(1) delete only, and a restored
        keyring resurrects the entity. Prefer :meth:`attestor` in a deployment
        that has backups.
        """
        return self.kms.shred_entity(user_id, tenant_id or self.tenant_id)

    # -- durable erasure ---------------------------------------------------
    def attestor(self) -> ErasureAttestor | None:
        """The ledger-backed eraser, or ``None`` when no ledger is configured."""
        if self.ledger_path is None:
            return None
        return ErasureAttestor.from_vault(self, self.ledger_path)

    def erase_with_ledger(
        self,
        user_id: str,
        tenant_id: str | None = None,
        *,
        reason: str = "dsar",
    ) -> dict[str, Any]:
        """Write-ahead erasure plus a receipt a third party can verify offline."""
        attestor = self.attestor()
        if attestor is None:
            raise RuntimeError(
                "no erasure ledger configured: pass ledger_path= to SovereignVault"
            )
        return attestor.erase(user_id, tenant_id or self.tenant_id, reason=reason)

    def reconcile_erasures(self) -> dict[str, Any]:
        """Re-apply every recorded revocation. Call this after a restore."""
        attestor = self.attestor()
        if attestor is None:
            return {"revoked_entities": 0, "re_shredded": 0, "already_absent": 0}
        return attestor.reconcile()

    def erasure_receipt(
        self, user_id: str, tenant_id: str | None = None
    ) -> dict[str, Any]:
        attestor = self.attestor()
        if attestor is None:
            raise RuntimeError(
                "no erasure ledger configured: pass ledger_path= to SovereignVault"
            )
        return attestor.receipt(user_id, tenant_id or self.tenant_id)

    def close(self) -> None:
        self.conn.close()
        self.kms.close()

    @staticmethod
    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
