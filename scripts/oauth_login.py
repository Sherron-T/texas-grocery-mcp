#!/usr/bin/env python3
"""One-time HEB sign-in for the mobile API: writes tokens.json.

Why
---
www.heb.com sits behind Incapsula, which blocks scripted requests ("Error 15")
whenever the account looks busy. HEB's mobile app instead signs in at
accounts.heb.com with OAuth (Authorization Code + PKCE) and calls a separate
API with a bearer token. With ``tokens.json`` next to ``auth.json`` the server
uses that API for product search/details, cart, curbside slots and orders, and
refreshes the token itself (cheap HTTP, no browser). This script does the one
sign-in that needs a human.

How
---
1. Start Chrome with remote debugging (same as for capture_session.py):

     "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \\
       --remote-debugging-port=9222 --user-data-dir=/tmp/heb-capture

2. Run:

     uv run --directory ~/code/texas-grocery-mcp --extra browser \\
       python scripts/oauth_login.py

   It opens HEB's sign-in page in a new tab of that Chrome. Sign in (and
   approve, if asked). HEB then redirects to the app link
   ``com.heb.myheb://oauth2redirect?code=...``, which Chrome can't open; the
   script reads it as it goes by, exchanges the code and saves tokens.json
   (mode 0600). If it doesn't see the redirect, press Enter and paste the
   ``com.heb.myheb://...`` URL (DevTools > Network shows it).

3. Restart the MCP server so it picks up the tokens.

The sign-in identifies as HEB's iOS app (its OAuth client ID), which is what
gets tokens for the mobile API.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import Page, Request, Response

# Must match texas_grocery_mcp.auth.oauth.REDIRECT_URI.
REDIRECT_PREFIX = "com.heb.myheb://"


def redirect_from(url: str | None, location: str | None) -> str | None:
    """The app-link redirect, if this request URL or Location header is one."""
    for candidate in (url, location):
        if candidate and candidate.startswith(REDIRECT_PREFIX):
            return candidate
    return None


async def _read_line() -> str:
    """Wait for Enter without blocking the event loop (daemon thread).

    End of input (stdin closed or not a terminal) is not Enter: the future
    then never resolves, so the caller keeps waiting for the redirect.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[str] = loop.create_future()

    def _read() -> None:
        try:
            line = sys.stdin.readline()
        except Exception:  # noqa: BLE001
            return
        if line:  # "" means EOF
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result(line))

    threading.Thread(target=_read, daemon=True).start()
    return await done


async def capture_redirect(cdp_url: str, start_url: str, timeout_s: float) -> str:
    """Open ``start_url`` in the CDP Chrome; return the app-link redirect URL.

    Watches every tab in that Chrome (sign-in can open popups) for a request
    to, or a redirect response pointing at, ``com.heb.myheb://``. Pressing
    Enter switches to pasting the URL by hand.
    """
    from playwright.async_api import async_playwright

    loop = asyncio.get_running_loop()
    found: asyncio.Future[str] = loop.create_future()

    def offer(url: str | None, location: str | None = None) -> None:
        hit = redirect_from(url, location)
        if hit and not found.done():
            found.set_result(hit)

    def on_request(request: Request) -> None:
        offer(request.url)

    def on_response(response: Response) -> None:
        with suppress(Exception):  # never crash the listener
            offer(response.url, response.headers.get("location"))

    def on_request_failed(request: Request) -> None:
        offer(request.url)

    def watch(page: Page) -> None:
        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)
        if not browser.contexts:
            sys.exit("no browser contexts on the CDP endpoint — is Chrome running with "
                     "--remote-debugging-port?")
        ctx = browser.contexts[0]
        for page in ctx.pages:
            watch(page)
        ctx.on("page", watch)

        page = await ctx.new_page()
        watch(page)  # don't rely on the "page" event's timing for our own tab
        try:
            await page.goto(start_url, wait_until="domcontentloaded")
        except Exception as e:  # noqa: BLE001 — e.g. the app link aborting a navigation
            if not found.done():
                print(f"(navigation note: {e.__class__.__name__})", file=sys.stderr)

        print("Sign in to HEB in the new Chrome tab. Waiting for the sign-in to finish...")
        print("(If nothing happens after you sign in, press Enter here to paste the "
              "com.heb.myheb://... URL yourself.)", flush=True)
        enter = asyncio.ensure_future(_read_line())
        done, _ = await asyncio.wait({found, enter}, timeout=timeout_s,
                                     return_when=asyncio.FIRST_COMPLETED)
        if found in done:
            result = found.result()
        elif enter in done:
            result = input("Paste the com.heb.myheb://oauth2redirect?... URL: ").strip()
        else:
            await browser.close()
            sys.exit(f"Timed out after {timeout_s:.0f}s waiting for the sign-in redirect.")
        enter.cancel()
        await browser.close()  # disconnects; your Chrome stays open
        return result


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--cdp-url", default="http://localhost:9222",
                    help="DevTools endpoint of the Chrome started with "
                    "--remote-debugging-port (default %(default)s)")
    ap.add_argument("--auth-dir", default=None,
                    help="where to write tokens.json (default: the directory of the "
                    "MCP's auth.json, normally ~/.texas-grocery-mcp)")
    ap.add_argument("--no-browser", action="store_true",
                    help="don't use Chrome over CDP; print the sign-in URL and paste the "
                    "redirect URL by hand")
    ap.add_argument("--prompt", choices=["login", "consent", "none"], default=None,
                    help="force HEB's sign-in prompt behaviour (default: HEB's choice)")
    ap.add_argument("--timeout", type=float, default=600.0,
                    help="seconds to wait for the sign-in (default %(default)s)")
    args = ap.parse_args()

    try:
        from texas_grocery_mcp.auth import oauth
    except ImportError:
        sys.exit("texas_grocery_mcp isn't importable. Run this with `uv run` from the repo.")

    if args.auth_dir:
        auth_dir = Path(args.auth_dir).expanduser()
    else:
        from texas_grocery_mcp.utils.config import get_settings

        auth_dir = Path(get_settings().auth_state_path).expanduser().parent

    ctx = oauth.create_oauth_context()
    url = oauth.build_auth_url(ctx, prompt=args.prompt)

    try:
        if args.no_browser:
            print("Open this URL in a browser and sign in:\n\n" + url + "\n")
            redirect = input("Paste the com.heb.myheb://oauth2redirect?... URL: ").strip()
        else:
            try:
                import playwright  # noqa: F401
            except ImportError:
                sys.exit("playwright is not installed (or use --no-browser).")
            redirect = asyncio.run(capture_redirect(args.cdp_url, url, args.timeout))
    except KeyboardInterrupt:
        sys.exit("\nCancelled; nothing written.")

    try:
        code = oauth.parse_redirect(redirect, expected_state=ctx.state)
        tokens: dict[str, Any] = oauth.exchange_code(code, ctx.code_verifier)
    except oauth.OAuthError as e:
        sys.exit(f"Sign-in failed: {e}")
    if not tokens.get("access_token"):
        sys.exit("HEB returned no access token; nothing written.")

    oauth.stamp_tokens(tokens)
    oauth.save_tokens(auth_dir, tokens)
    path = oauth.tokens_path(auth_dir)
    print(f"wrote {path} (expires {tokens['expires_at']}, "
          f"refresh token {'saved' if tokens.get('refresh_token') else 'MISSING'})")
    print("Restart the MCP server (e.g. quit and reopen Claude) so it uses the tokens.")


if __name__ == "__main__":
    main()
