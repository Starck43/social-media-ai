"""Secret-free resource pins for plan revisions and run admissions."""

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field

from app.core.config import settings
from app.integrations.catalog.task_capabilities import PinKind
from app.services.social.vk_access import VKSelection, parse_vk_selection


@dataclass(frozen=True)
class VKCredentialPin:
    selection: VKSelection
    kind: PinKind = field(default=PinKind.VK_CREDENTIAL, init=False)


@dataclass(frozen=True)
class TelegramGrantPin:
    grant_id: int
    authorization_revision: int
    kind: PinKind = field(default=PinKind.GRANT, init=False)

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in (self.grant_id, self.authorization_revision)):
            raise ValueError("invalid_telegram_grant_pin")


@dataclass(frozen=True)
class WorkspaceAccountPin:
    """Opaque identity derived only from an already authorized connection."""

    digest: str
    connection_id: int | None = None
    kind: PinKind = field(default=PinKind.ACCOUNT, init=False)

    def __post_init__(self):
        if not isinstance(self.digest, str) or re.fullmatch(r"[a-f0-9]{64}", self.digest) is None:
            raise ValueError("invalid_account_pin")
        if self.connection_id is not None and (type(self.connection_id) is not int or self.connection_id <= 0):
            raise ValueError("invalid_account_pin")

    @classmethod
    def from_connection(cls, row, *, source_id=None, grant=None):
        values = (row.tenant_id, row.id, row.owner_user_id, row.provider_id, row.auth_method, row.account_key)
        domain = b"task-account-v1\0"
        connection_id = None
        if grant is not None:
            domain = b"task-grant-v1\0"
            values += (grant,)
        if source_id is not None:
            domain = b"task-social-account-v1\0"
            values += (source_id,)
            connection_id = row.id
        payload = json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
        digest = hmac.digest(settings.SECRET_KEY.encode(), domain + payload, "sha256")
        return cls(digest.hex(), connection_id)


@dataclass(frozen=True)
class WorkspaceConnectionPin:
    """Opaque connection pin for CRM and other connection-scoped capabilities (`PinKind.CONNECTION`)."""

    digest: str
    kind: PinKind = field(default=PinKind.CONNECTION, init=False)

    def __post_init__(self):
        if not isinstance(self.digest, str) or re.fullmatch(r"[a-f0-9]{64}", self.digest) is None:
            raise ValueError("invalid_connection_pin")

    @classmethod
    def from_connection(cls, row):
        values = (row.tenant_id, row.id, row.owner_user_id, row.provider_id, row.auth_method, row.account_key)
        payload = json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
        digest = hmac.digest(settings.SECRET_KEY.encode(), b"task-connection-v1\0" + payload, "sha256")
        return cls(digest.hex())


CredentialPin = VKCredentialPin | TelegramGrantPin | WorkspaceAccountPin | WorkspaceConnectionPin
PIN_TYPES = {
    PinKind.VK_CREDENTIAL: VKCredentialPin,
    PinKind.GRANT: TelegramGrantPin,
    PinKind.ACCOUNT: WorkspaceAccountPin,
    PinKind.CONNECTION: WorkspaceConnectionPin,
}


def parse_credential_pin(raw: object) -> CredentialPin | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping) and isinstance(raw.get("kind"), str):
        fields = set(raw) - {"kind"}
        match raw["kind"]:
            case PinKind.VK_CREDENTIAL if fields == {"selection"}:
                return VKCredentialPin(parse_vk_selection(raw["selection"]))
            case PinKind.GRANT if fields == {"grant_id", "authorization_revision"}:
                return TelegramGrantPin(raw["grant_id"], raw["authorization_revision"])
            case PinKind.ACCOUNT if "digest" in fields and fields <= {"digest", "connection_id"}:
                return WorkspaceAccountPin(raw["digest"], raw.get("connection_id"))
            case PinKind.CONNECTION if fields == {"digest"}:
                return WorkspaceConnectionPin(raw["digest"])
    raise ValueError("invalid_credential_pin")


def legacy_credential_pin(*, vk_access=None, telegram_grant=None, workspace_account=None):
    if sum(item is not None for item in (vk_access, telegram_grant, workspace_account)) > 1:
        raise ValueError("ambiguous_credential_pin")
    if vk_access is not None:
        if not isinstance(vk_access, VKSelection):
            raise ValueError("invalid_credential_pin")
        return VKCredentialPin(vk_access)
    if telegram_grant is not None and not isinstance(telegram_grant, TelegramGrantPin):
        raise ValueError("invalid_credential_pin")
    if workspace_account is not None and not isinstance(workspace_account, WorkspaceAccountPin):
        raise ValueError("invalid_credential_pin")
    return telegram_grant if telegram_grant is not None else workspace_account


def read_credential_pin(raw, *, admission=False) -> CredentialPin | None:
    """Read the original plan or admission format at its serialization boundary."""
    vk = raw.get("vk_access")
    grant = raw.get("telegram_grant")
    account = raw.get("workspace_account")
    current = raw.get("credential_pin")
    if current is not None:
        if any(value is not None for value in (vk, grant, account)):
            raise ValueError("ambiguous_credential_pin")
        return parse_credential_pin(current)
    if grant is not None:
        if admission and isinstance(grant, Mapping) and set(grant) == {"grant_id", "authorization_revision"}:
            grant = TelegramGrantPin(**grant)
        elif not admission and isinstance(grant, (tuple, list)) and len(grant) == 2:
            grant = TelegramGrantPin(*grant)
        else:
            raise ValueError("invalid_telegram_grant_pin")
    if account is not None:
        if admission and isinstance(account, Mapping) and set(account) == {"digest"}:
            account = WorkspaceAccountPin(**account)
        elif not admission:
            account = WorkspaceAccountPin(account)
        else:
            raise ValueError("invalid_account_pin")
    return legacy_credential_pin(
        vk_access=parse_vk_selection(vk) if vk is not None else None,
        telegram_grant=grant,
        workspace_account=account,
    )


_BINDING_IDENTITY_KEYS = frozenset({"name", "capability", "resource_id", "path", "credential_pin"})
_CANONICAL_BINDING_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_RESOURCE_ID = 2147483647


def validate_binding_name(name: object) -> str:
    """Validate canonical execution-plan binding name (`^[a-z][a-z0-9_]{0,63}$`)."""
    if not isinstance(name, str) or _CANONICAL_BINDING_NAME_RE.fullmatch(name) is None:
        raise ValueError("invalid_resource_binding")
    return name


def binding_identity(binding: object) -> str:
    """Deterministic secret-free identity for one explicit or canonical resource binding.

    Accepts either a discovery binding mapping or a canonical plan `Binding`
    (dict or model with validated `name`). Hashes capability, resource_id, path,
    and credential_pin so discovery and canonical plan bindings share one identity,
    two permitted folders in the same account keep distinct identities, and pin
    rotations change the identity.
    """
    if isinstance(binding, Mapping):
        if set(binding) - _BINDING_IDENTITY_KEYS:
            raise ValueError("invalid_resource_binding")
        if "name" in binding:
            validate_binding_name(binding["name"])
        capability = binding.get("capability")
        resource_id = binding.get("resource_id")
        path = binding.get("path")
        raw_pin = binding.get("credential_pin")
    elif all(hasattr(binding, attr) for attr in ("name", "capability", "resource_id", "path", "credential_pin")):
        validate_binding_name(getattr(binding, "name"))
        capability = getattr(binding, "capability")
        resource_id = getattr(binding, "resource_id")
        path = getattr(binding, "path")
        raw_pin = getattr(binding, "credential_pin")
    else:
        raise ValueError("invalid_resource_binding")
    if not isinstance(capability, str) or not capability or len(capability) > 80:
        raise ValueError("invalid_resource_binding")
    if type(resource_id) is not int or resource_id <= 0 or resource_id > _MAX_RESOURCE_ID:
        raise ValueError("invalid_resource_binding")
    if path is not None and (not isinstance(path, str) or len(path) > 1024):
        raise ValueError("invalid_resource_binding")
    # Compact VK service pins omit credential_id. Hash the same typed form
    # as Binding.normalize_pin, including defaults such as credential_id=None.
    pin = parse_credential_pin(raw_pin)
    canonical = {
        "capability": capability,
        "resource_id": resource_id,
        "path": path,
        "credential_pin": asdict(pin) if pin is not None else None,
    }
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(b"task-binding-id-v1\0" + payload).hexdigest()
