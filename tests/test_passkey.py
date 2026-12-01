import base64
import hashlib
import json
import uuid

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from darkspace.client import BrightspaceError
from darkspace.passkey import (
    Passkey,
    attach_virtual_authenticator,
    load_passkey,
    read_sign_count,
    save_counter,
    save_passkey,
)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def make_key(curve=None):
    key = ec.generate_private_key(curve or ec.SECP256R1())
    der = key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key, der


def bitwarden_credential(der: bytes, rp_id="login.microsoft.com", cred_id=None):
    return {
        "credentialId": cred_id or str(uuid.UUID(int=7)),
        "keyType": "public-key",
        "keyAlgorithm": "ECDSA",
        "keyCurve": "P-256",
        "keyValue": b64url(der),
        "rpId": rp_id,
        "userHandle": b64url(b"handle"),
        "userName": "student@purdue.edu",
        "counter": "0",
        "discoverable": "true",
    }


def test_from_bw_get_item():
    _, der = make_key()
    item = {"name": "Purdue server", "login": {"fido2Credentials": [bitwarden_credential(der)]}}
    passkey = Passkey.from_bitwarden(item)
    assert passkey.credential_id == uuid.UUID(int=7).bytes
    assert passkey.private_key == der
    assert passkey.user_handle == b"handle"
    assert passkey.user_name == "student@purdue.edu"


def test_b64_credential_id_and_roundtrip():
    _, der = make_key()
    raw = bitwarden_credential(der, cred_id="b64." + b64url(b"\x01\x02\x03"))
    passkey = Passkey.from_bitwarden(raw)
    assert passkey.credential_id == b"\x01\x02\x03"
    assert Passkey.from_bitwarden(passkey.to_bitwarden()) == passkey


def test_export_picks_the_microsoft_passkey():
    _, der = make_key()
    export = {
        "items": [
            {"login": {"fido2Credentials": [bitwarden_credential(der, rp_id="github.com")]}},
            {"login": {"fido2Credentials": [bitwarden_credential(der)]}},
        ]
    }
    assert Passkey.from_bitwarden(export).rp_id == "login.microsoft.com"


def test_rejects_other_curves_and_empty_input():
    _, der = make_key(ec.SECP384R1())
    with pytest.raises(BrightspaceError, match="P-256"):
        Passkey.from_bitwarden(bitwarden_credential(der))
    with pytest.raises(BrightspaceError, match="does not contain"):
        Passkey.from_bitwarden({"login": {}})


def test_counter_is_kept_across_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("DARKSPACE_PASSKEY_FILE", raising=False)
    _, der = make_key()
    passkey = Passkey.from_bitwarden(bitwarden_credential(der))
    save_passkey(passkey)
    passkey.sign_count = 5
    save_counter(passkey)
    assert load_passkey().sign_count == 5

    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"login": {"fido2Credentials": [bitwarden_credential(der)]}}))
    monkeypatch.setenv("DARKSPACE_PASSKEY_FILE", str(secret))
    assert load_passkey().sign_count == 5


@pytest.mark.anyio
async def test_virtual_authenticator_signs_with_imported_key():
    playwright = pytest.importorskip("playwright.async_api")
    key, der = make_key()
    passkey = Passkey.from_bitwarden(bitwarden_credential(der, rp_id="localhost"))

    async with playwright.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True, channel="chromium")
        except playwright.Error as exc:
            pytest.skip(f"Chromium is not installed: {exc}")
        context = await browser.new_context()
        page = await context.new_page()
        await page.route("http://localhost/", lambda r: r.fulfill(body="<!doctype html>"))
        await page.goto("http://localhost/")
        handle = await attach_virtual_authenticator(context, page, passkey)
        result = await page.evaluate(
            """async () => {
                const c = await navigator.credentials.get({publicKey: {
                    challenge: new Uint8Array([1, 2, 3]), rpId: 'localhost',
                    userVerification: 'required', allowCredentials: []}});
                const enc = b => btoa(String.fromCharCode(...new Uint8Array(b)));
                return {id: enc(c.rawId), ad: enc(c.response.authenticatorData),
                        cd: enc(c.response.clientDataJSON), sig: enc(c.response.signature)};
            }"""
        )
        sign_count = await read_sign_count(handle, passkey)
        await browser.close()

    data, client_data, signature = (base64.b64decode(result[k]) for k in ("ad", "cd", "sig"))
    key.public_key().verify(
        signature, data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
    )
    assert base64.b64decode(result["id"]) == passkey.credential_id
    assert data[32] & 0b101 == 0b101
    assert sign_count == 1
