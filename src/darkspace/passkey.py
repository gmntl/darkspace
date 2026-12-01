"""A passkey exported from Bitwarden, used through a Chromium virtual authenticator."""

from __future__ import annotations

import base64
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_private_key

from darkspace.client import BrightspaceError
from darkspace.state import state_dir, write_private

MICROSOFT_RP_IDS = ("login.microsoft.com", "login.microsoftonline.com")


def _b64decode(value: str) -> bytes:
    value = value.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(value + "=" * (-len(value) % 4))


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode()


def _credential_id(value: str) -> bytes:
    """Decode a Bitwarden credentialId: a GUID, or base64url with a "b64." prefix."""
    if value.startswith("b64."):
        return _b64decode(value[4:])
    try:
        return uuid.UUID(value).bytes
    except ValueError:
        return _b64decode(value)


def _find_credentials(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [c for item in data for c in _find_credentials(item)]
    if not isinstance(data, dict):
        return []
    if "keyValue" in data:
        return [data]
    if "items" in data:
        return _find_credentials(data["items"])
    return _find_credentials((data.get("login") or {}).get("fido2Credentials") or [])


@dataclass
class Passkey:
    credential_id: bytes
    private_key: bytes
    rp_id: str
    user_handle: bytes
    user_name: str | None
    sign_count: int = 0

    @classmethod
    def from_bitwarden(cls, data: Any) -> Passkey:
        """Read a passkey from `bw get item` output, a Bitwarden JSON export or one credential."""
        credentials = _find_credentials(data)
        microsoft = [c for c in credentials if c.get("rpId") in MICROSOFT_RP_IDS]
        if len(microsoft) == 1 or (not microsoft and len(credentials) == 1):
            raw = (microsoft or credentials)[0]
        elif not credentials:
            raise BrightspaceError("The JSON does not contain a passkey (login.fido2Credentials).")
        else:
            raise BrightspaceError(
                f"The JSON contains {len(microsoft) or len(credentials)} passkeys. "
                "Export only the Bitwarden item of the passkey for the server."
            )
        try:
            passkey = cls(
                credential_id=_credential_id(raw["credentialId"]),
                private_key=_b64decode(raw["keyValue"]),
                rp_id=raw["rpId"],
                user_handle=_b64decode(raw.get("userHandle") or ""),
                user_name=raw.get("userName") or None,
                sign_count=int(raw.get("counter") or 0),
            )
        except (KeyError, ValueError) as exc:
            raise BrightspaceError(f"The passkey JSON is not valid: {exc}") from exc
        passkey.validate()
        return passkey

    def validate(self) -> None:
        try:
            key = load_der_private_key(self.private_key, password=None)
        except ValueError as exc:
            raise BrightspaceError("The passkey private key is not a PKCS#8 key.") from exc
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise BrightspaceError("Only ES256 (P-256) passkeys are supported.")

    def to_bitwarden(self) -> dict[str, Any]:
        return {
            "credentialId": "b64." + base64.urlsafe_b64encode(self.credential_id).decode(),
            "keyValue": base64.urlsafe_b64encode(self.private_key).decode(),
            "rpId": self.rp_id,
            "userHandle": base64.urlsafe_b64encode(self.user_handle).decode(),
            "userName": self.user_name,
            "counter": str(self.sign_count),
        }

    def to_cdp(self) -> dict[str, Any]:
        return {
            "credentialId": _b64(self.credential_id),
            "isResidentCredential": True,
            "rpId": self.rp_id,
            "privateKey": _b64(self.private_key),
            "userHandle": _b64(self.user_handle),
            "signCount": self.sign_count,
        }


def passkey_file() -> Path:
    return state_dir() / "passkey.json"


def counter_file() -> Path:
    return state_dir() / "passkey-counter.json"


def load_passkey() -> Passkey | None:
    """Load the passkey from DARKSPACE_PASSKEY_FILE or the state folder, with the saved counter."""
    path = Path(os.environ.get("DARKSPACE_PASSKEY_FILE") or passkey_file())
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise BrightspaceError(f"Cannot read the passkey file {path}: {exc}") from exc
    passkey = Passkey.from_bitwarden(data)
    try:
        counters = json.loads(counter_file().read_text())
    except (OSError, ValueError):
        counters = {}
    passkey.sign_count = max(passkey.sign_count, int(counters.get(_b64(passkey.credential_id), 0)))
    return passkey


def save_passkey(passkey: Passkey) -> None:
    write_private(passkey_file(), passkey.to_bitwarden())
    save_counter(passkey)


def save_counter(passkey: Passkey) -> None:
    write_private(counter_file(), {_b64(passkey.credential_id): passkey.sign_count})


async def attach_virtual_authenticator(
    context: Any, page: Any, passkey: Passkey
) -> tuple[Any, str]:
    """Answer all WebAuthn requests of the page with the passkey."""
    cdp = await context.new_cdp_session(page)
    await cdp.send("WebAuthn.enable", {"enableUI": False})
    authenticator = await cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "ctap2Version": "ctap2_1",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )
    authenticator_id = authenticator["authenticatorId"]
    await cdp.send(
        "WebAuthn.addCredential",
        {"authenticatorId": authenticator_id, "credential": passkey.to_cdp()},
    )
    return cdp, authenticator_id


async def read_sign_count(handle: tuple[Any, str], passkey: Passkey) -> int:
    cdp, authenticator_id = handle
    result = await cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})
    wanted = _b64(passkey.credential_id)
    counts = [c["signCount"] for c in result["credentials"] if c["credentialId"] == wanted]
    return max(counts, default=passkey.sign_count)
