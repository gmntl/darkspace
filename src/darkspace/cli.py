"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from darkspace.auth import Session, browser_login, logout, session_file
from darkspace.client import BrightspaceError, Config
from darkspace.passkey import Passkey, counter_file, load_passkey, passkey_file, save_passkey


async def _status() -> None:
    from darkspace import server

    try:
        print(json.dumps(await server.whoami(), indent=2))
    finally:
        if server._client is not None:
            await server._client.aclose()


async def _login(browser: str | None, timeout: float, show: bool) -> None:
    base_url = Config.from_env().base_url
    previous = Session.load(base_url)
    passkey = load_passkey()
    if passkey:
        print(f"Signing in to {base_url} with the imported passkey.", file=sys.stderr)
    else:
        print(
            f"Opening a browser for {base_url}.\n"
            "Sign in with your passkey. When Microsoft asks 'Stay signed in?', select Yes.\n"
            "darkspace needs this to log in again without you when the session expires.",
            file=sys.stderr,
        )
    session = await browser_login(
        base_url,
        headless=bool(passkey) and not show,
        timeout=timeout,
        login_url=previous.login_url if previous else None,
        executable=browser or (previous.browser if previous else None),
        passkey=passkey,
    )
    session.save()
    print(f"Logged in. The session is in {session_file()}.", file=sys.stderr)


def _import_passkey(source: str) -> None:
    text = sys.stdin.read() if source == "-" else Path(source).read_text()
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise BrightspaceError(f"The input is not JSON: {exc}") from exc
    passkey = Passkey.from_bitwarden(data)
    save_passkey(passkey)
    print(
        f"Imported the passkey for {passkey.user_name or 'unknown user'} ({passkey.rp_id}) "
        f"to {passkey_file()}.",
        file=sys.stderr,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="darkspace", description="MCP server for Brightspace.")
    commands = parser.add_subparsers(dest="command")

    serve = commands.add_parser("serve", help="Run the MCP server. This is the default.")
    serve.add_argument("--http", action="store_true", help="Use Streamable HTTP, not stdio.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--path", default="/mcp")

    login = commands.add_parser("login", help="Log in through single sign-on.")
    login.add_argument("--browser", help="Path to a Chromium-based browser executable.")
    login.add_argument("--timeout", type=float, default=300.0, help="Seconds to wait.")
    login.add_argument("--show", action="store_true", help="Show the window with a passkey.")

    commands.add_parser("logout", help="Delete the saved session and browser profile.")
    commands.add_parser("status", help="Show the logged-in user.")

    passkey = commands.add_parser("passkey", help="Manage the passkey for automatic sign-in.")
    passkey_commands = passkey.add_subparsers(dest="passkey_command", required=True)
    imp = passkey_commands.add_parser("import", help="Import a passkey from Bitwarden JSON.")
    imp.add_argument("file", nargs="?", default="-", help="JSON file. The default is stdin.")
    passkey_commands.add_parser("remove", help="Delete the imported passkey.")

    parser.set_defaults(http=False)
    args = parser.parse_args(argv)

    try:
        match args.command:
            case "serve" if args.http:
                from darkspace.transport import serve as serve_http

                serve_http(args.host, args.port, args.path)
            case None | "serve":
                from darkspace.server import mcp

                mcp.run("stdio")
            case "login":
                asyncio.run(_login(args.browser, args.timeout, args.show))
            case "logout":
                logout()
                print("Deleted the saved session and browser profile.", file=sys.stderr)
            case "status":
                asyncio.run(_status())
            case "passkey" if args.passkey_command == "import":
                _import_passkey(args.file)
            case "passkey":
                passkey_file().unlink(missing_ok=True)
                counter_file().unlink(missing_ok=True)
                print("Deleted the imported passkey.", file=sys.stderr)
    except BrightspaceError as exc:
        sys.exit(f"darkspace: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
