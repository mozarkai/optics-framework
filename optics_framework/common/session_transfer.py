"""The portable part of an idle session and proof that its source released it."""

import hashlib
import hmac
import json
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from optics_framework.common.models import ApiData, ModuleData, PopupRule

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024


class DriverBinding(BaseModel):
    name: str
    params: dict[str, Any]
    endpoint: str | None = None
    device_id: str | None = None


class SessionState(BaseModel):
    variables: dict[str, list[str]]
    secrets: list[str]
    modules: ModuleData | None
    apis: ApiData | None
    popup_rules: list[PopupRule]
    templates: dict[str, dict[str, str]]
    driver: DriverBinding | None
    pinned_to: str | None
    workspace_hash: str | None = None
    incarnation: str | None = None
    pending_events: list[dict[str, Any]] = Field(default_factory=list)


class SessionSnapshot(BaseModel):
    format_version: Literal[1] = 1
    source: UUID
    session_id: UUID
    recipe: dict[str, Any]
    state: SessionState

    def digest(self) -> str:
        data = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise TransferError(413, "The session snapshot exceeds 10 MiB.")
        return hashlib.sha256(data).hexdigest()


class ExportedSession(BaseModel):
    snapshot: SessionSnapshot
    digest: Digest


class MoveSession(BaseModel):
    destination: UUID
    digest: Digest


class Release(BaseModel):
    transfer_id: UUID
    destination: UUID
    signature: Digest

    @classmethod
    def sign(cls, key: bytes, transfer_id: UUID, move: MoveSession) -> "Release":
        message = f"optics-session-v1/{transfer_id}/{move.destination}/{move.digest}".encode("ascii")
        return cls(transfer_id=transfer_id, destination=move.destination,
                   signature=hmac.digest(key, message, "sha256").hex())


class SessionTransfer(BaseModel):
    snapshot: SessionSnapshot
    release: Release

    def verify(self, key: bytes, destination: UUID) -> None:
        release = self.release
        move = MoveSession(destination=destination, digest=self.snapshot.digest())
        expected = Release.sign(key, release.transfer_id, move)
        if release.destination != destination or not hmac.compare_digest(release.signature, expected.signature):
            raise TransferError(403, "The source did not release this snapshot to this store.")


class TransferError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
