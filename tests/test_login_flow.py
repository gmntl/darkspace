"""The passkey login against fake Brightspace and Microsoft pages."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from darkspace import auth
from darkspace.passkey import Passkey, load_passkey
from tests.test_passkey import bitwarden_credential, make_key

pytestmark = pytest.mark.anyio

BASE = "https://purdue.brightspace.com"

USERNAME_PAGE = """<!doctype html><title>Sign in to your account</title>
<input id="i0116" name="loginfmt" type="email">
<input id="idSIButton9" type="submit" value="Next">
<div id="opts" onclick="document.getElementById('menu').hidden = false">Sign-in options</div>
<div id="menu" hidden>
  <div onclick="location = 'https://login.microsoft.com/fido'">
    <div>Face, fingerprint, PIN or security key</div><div>Use your device to sign in</div>
  </div>
  <div>Sign in with GitHub</div>
</div>"""

FIDO_PAGE = """<!doctype html><script>
(async () => {
  const c = await navigator.credentials.get({publicKey: {
    challenge: new Uint8Array([9, 9, 9]), rpId: 'login.microsoft.com',
    userVerification: 'required', allowCredentials: []}});
  const enc = b => encodeURIComponent(btoa(String.fromCharCode(...new Uint8Array(b))));
  location = 'https://login.microsoftonline.com/kmsi?ad=' + enc(c.response.authenticatorData)
    + '&cd=' + enc(c.response.clientDataJSON) + '&sig=' + enc(c.response.signature);
})();
</script>"""

KMSI_PAGE = """<!doctype html><div>Stay signed in?</div>
<input id="idBtn_Back" type="button" value="No">
<input id="idSIButton9" type="submit" value="Yes"
  onclick="location = 'https://purdue.brightspace.com/d2l/home?signed=1'">"""


async def test_passkey_login_through_fake_microsoft(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    key, der = make_key()
    passkey = Passkey.from_bitwarden(bitwarden_credential(der))
    verified: list[bool] = []
    errors: list[str] = []

    async def handle(route):
        url = urlparse(route.request.url)
        html = {"content_type": "text/html"}
        if url.netloc == "purdue.brightspace.com":
            if url.path == auth.SAML_INITIATE_PATH:
                redirect = "<script>location.replace('https://login.microsoftonline.com/tenant/saml2')</script>"
                return await route.fulfill(body=redirect, **html)
            if url.path == "/d2l/home":
                cookie = "d2lSessionVal=good; Path=/; Secure" if "signed=1" in url.query else ""
                return await route.fulfill(body="home", headers={"Set-Cookie": cookie}, **html)
            if url.path == auth.SESSION_CHECK_PATH:
                ok = "d2lSessionVal=good" in (await route.request.all_headers()).get("cookie", "")
                return await route.fulfill(status=200 if ok else 403, body="{}")
        if url.netloc == "login.microsoftonline.com" and url.path == "/tenant/saml2":
            return await route.fulfill(body=USERNAME_PAGE, **html)
        if url.netloc == "login.microsoft.com" and url.path == "/fido":
            return await route.fulfill(body=FIDO_PAGE, **html)
        if url.netloc == "login.microsoftonline.com" and url.path == "/kmsi":
            q = {k: base64.b64decode(v[0]) for k, v in parse_qs(url.query).items()}
            client_data = json.loads(q["cd"])
            assert client_data["origin"] == "https://login.microsoft.com"
            key.public_key().verify(
                q["sig"], q["ad"] + hashlib.sha256(q["cd"]).digest(), ec.ECDSA(hashes.SHA256())
            )
            verified.append(True)
            return await route.fulfill(body=KMSI_PAGE, **html)
        await route.abort()

    original = playwright.BrowserType.launch_persistent_context

    async def launch_with_routes(self, *args, **kwargs):
        context = await original(self, *args, **kwargs)

        async def logged(route):
            try:
                await handle(route)
            except Exception as exc:
                errors.append(f"{route.request.url[:80]}: {exc!r}")
                await route.abort()

        await context.route("**/*", logged)
        return context

    monkeypatch.setattr(playwright.BrowserType, "launch_persistent_context", launch_with_routes)

    try:
        session = await auth.browser_login(BASE, headless=True, timeout=30, passkey=passkey)
    except auth.BrightspaceError as exc:
        if "Cannot start the browser" in str(exc):
            pytest.skip(str(exc))
        raise AssertionError(errors) from None

    assert verified == [True]
    assert session.cookies["d2lSessionVal"] == "good"
    assert session.login_url == auth.DEFAULT_LOGIN_URLS["purdue.brightspace.com"]
    assert passkey.sign_count == 1
    monkeypatch.setenv("DARKSPACE_PASSKEY_FILE", str(tmp_path / "pk.json"))
    (tmp_path / "pk.json").write_text(json.dumps(bitwarden_credential(der)))
    assert load_passkey().sign_count == 1
