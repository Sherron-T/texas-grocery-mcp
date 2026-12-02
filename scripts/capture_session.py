#!/usr/bin/env python3
"""Capture a live, human-authenticated HEB session into a Playwright
storageState JSON (cookies + localStorage) for this MCP's ``auth.json``,
plus the GraphQL persisted-query hashes your real browser is sending.

Why this exists
---------------
HEB's reese84/Incapsula anti-bot rejects automated and headless logins
(HTTP 401 / "Error 15"). That means the embedded ``session_refresh`` *cannot*
re-establish a session once it has fully expired — it can only keep an
already-valid session warm. The reliable recovery is a **human** login in a
**real** Chrome (real browser + residential IP pass the anti-bot), then
transplanting that session into ``auth.json``.

The same block breaks hash self-heal (``clients/hash_rediscover.py``), which
uses a headless browser to re-learn rotated persisted-query hashes. So while
attached to your real Chrome, this script also records the
``operationName -> sha256Hash`` pairs from the GraphQL requests the site makes
as you click around, and merges them into ``hash_overrides.json`` (the file
``HashStore`` in ``clients/graphql.py`` loads at startup).

This is NOT the Playwright-MCP ``browser_navigate``/``browser_run_code`` flow:
that drives an *automated* browser, which HEB blocks, and which you can't
interactively log into. This script only reads from a real Chrome you started
yourself and drive by hand.

Flow
----
1. Launch a real Chrome with a CLEAN profile + remote debugging, e.g.:

     # Windows
     "%ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe" ^
       --remote-debugging-port=9222 --user-data-dir=%TEMP%\\heb-capture ^
       https://www.heb.com/my-account/login

     # macOS
     "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
       --remote-debugging-port=9222 --user-data-dir=/tmp/heb-capture \
       https://www.heb.com/my-account/login

     # Linux
     google-chrome --remote-debugging-port=9222 \
       --user-data-dir=/tmp/heb-capture https://www.heb.com/my-account/login

2. Log in as a human in that window (handle any 2FA / CAPTCHA). Land on a
   logged-in page (My Account or the cart).

3. Run this script:

     python scripts/capture_session.py --out /path/to/auth.json

   It then asks you to open your cart, change your store and use store search
   in that Chrome window (so the site fires those GraphQL operations), and to
   press Enter here when done. It writes:

     - ``--out`` (auth.json): cookies + localStorage
     - ``browser_ua.txt`` next to ``--out``: the browser's User-Agent
     - ``--hashes-out`` (default: ``hash_overrides.json`` next to ``--out``):
       captured hashes merged into any existing overrides

4. Verify by calling the ``session_status`` MCP tool (expect
   ``authenticated: true``), after restarting the MCP so it reloads the
   hash overrides. If the MCP runs elsewhere (e.g. a container), copy the
   produced files onto its auth volume first.

Note: ``connect_over_cdp()`` captures cookies but NOT localStorage, so
localStorage is read explicitly from the open page(s) — HEB keeps a ``reese84``
anti-bot token there in addition to the cookie, and the session is rejected
without it.

Requires: ``pip install playwright`` (the package only — no ``playwright
install`` browser download is needed, since this attaches to your existing
Chrome over CDP). Listing which known operations are still missing also needs
the texas-grocery-mcp package importable (e.g. run with ``uv run``).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import Page, Request, Response

HASH_OVERRIDES_FILENAME = "hash_overrides.json"
OP_DUMP_FILENAME = "op_dump.json"

# What to do in the browser to make HEB's frontend fire each known operation.
# Only used to make the "still missing" report actionable.
OPERATION_HINTS: dict[str, str] = {
    "ShopNavigation": "load the heb.com home page",
    "alertEntryPoint": "load the heb.com home page",
    "cartEstimated": "open your cart",
    "typeaheadContent": "type in the product search box",
    "cartItemV2": "add an item to the cart or change a quantity",
    "StorePickerSearch": "open the store picker and search a ZIP or city",
    "CouponClip": "clip a coupon",
    "SelectPickupFulfillment": "change your store (re-selecting your current one works)",
}

HASHES_PROMPT = """
Recording GraphQL persisted-query hashes from that Chrome window.
While logged in to heb.com there:
  1. Open your cart                     (cartEstimated)
  2. Change your store                  (SelectPickupFulfillment)
     - re-selecting your current store is enough
  3. In that store picker, search a ZIP or city  (StorePickerSearch)
New operations are listed below as they are seen.
Press Enter here when you're done.
"""


def _graphql_entries(method: str, url: str, post_data: str | bytes | None) -> list[Any]:
    """Operation objects in a GraphQL POST body (batched or single), else ``[]``."""
    if method.upper() != "POST" or "graphql" not in url.lower() or not post_data:
        return []
    try:
        body: Any = json.loads(post_data)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return []
    return body if isinstance(body, list) else [body]


def _persisted_hash(entry: dict[str, Any]) -> str | None:
    extensions = entry.get("extensions")
    persisted = extensions.get("persistedQuery") if isinstance(extensions, dict) else None
    sha = persisted.get("sha256Hash") if isinstance(persisted, dict) else None
    return sha if isinstance(sha, str) and sha else None


def extract_persisted_hashes(
    method: str, url: str, post_data: str | bytes | None
) -> dict[str, str]:
    """Return ``{operationName: sha256Hash}`` found in one GraphQL request.

    Only POSTs to a URL containing ``graphql`` count. The body may be a single
    operation object or an Apollo-style batched array of them. Entries without
    both a non-empty ``operationName`` and
    ``extensions.persistedQuery.sha256Hash`` are skipped, and a body that
    isn't JSON yields ``{}``.
    """
    found: dict[str, str] = {}
    for entry in _graphql_entries(method, url, post_data):
        if not isinstance(entry, dict):
            continue
        op = entry.get("operationName")
        sha = _persisted_hash(entry)
        if isinstance(op, str) and op and sha:
            found[op] = sha
    return found


def pair_operation_calls(
    method: str,
    url: str,
    post_data: str | bytes | None,
    response_body: Any,
    ops: frozenset[str] | set[str],
) -> list[dict[str, Any]]:
    """Pair request entries for the named ops with their response entries.

    For a batched request the response is an array in the same order, so
    entries are matched by position; a single request has a single response.
    Each result holds ``operationName``, ``sha256Hash``, ``variables`` and
    ``response`` (``None`` if the response had no entry at that position).
    ``"*"`` in ``ops`` matches every named operation.
    """
    entries = _graphql_entries(method, url, post_data)
    batched = len(entries) > 1 or (bool(entries) and isinstance(response_body, list))
    responses = response_body if batched and isinstance(response_body, list) else [response_body]
    match_all = "*" in ops
    calls: list[dict[str, Any]] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("operationName"), str):
            continue
        if not match_all and entry["operationName"] not in ops:
            continue
        calls.append(
            {
                "operationName": entry["operationName"],
                "sha256Hash": _persisted_hash(entry),
                "variables": entry.get("variables"),
                "response": responses[i] if i < len(responses) else None,
            }
        )
    return calls


def default_hashes_path(out: str | Path) -> Path:
    """``hash_overrides.json`` in the same directory as the auth.json output."""
    return Path(out).expanduser().resolve().parent / HASH_OVERRIDES_FILENAME


def load_hash_overrides(path: Path) -> dict[str, str]:
    """Read a flat ``{op: sha}`` overrides file; a missing file is ``{}``.

    Raises ``ValueError`` if the file exists but isn't a JSON object, so the
    caller can refuse to overwrite it. Non-string entries are dropped, the
    same way ``HashStore`` ignores them.
    """
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not contain a JSON object")
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def merge_hash_overrides(
    existing: dict[str, str], captured: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Merge captured hashes over existing overrides.

    Returns ``(merged, changed)`` where ``changed`` holds the captured ops that
    were absent from ``existing`` or had a different hash there.
    """
    changed = {op: sha for op, sha in captured.items() if existing.get(op) != sha}
    return {**existing, **captured}, changed


def write_hash_overrides(path: Path, overrides: dict[str, str]) -> None:
    """Write overrides in the format ``HashStore`` reads and writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(overrides, indent=2, sort_keys=True), encoding="utf-8")


def write_private_json(path: Path, data: Any) -> None:
    """Write JSON readable only by you (0600), atomically.

    Used for auth.json (session cookies) and op dumps (searched addresses).
    It writes a unique temp file and renames it over ``path``: the MCP server
    may be saving the same auth.json from its keep-warm loop at that moment,
    and two plain writes can interleave into a corrupt file. The renamed file
    is new, so a pre-existing file's looser mode doesn't carry over.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:  # mkstemp: mode 0600
            json.dump(data, fh, indent=2)
        os.replace(temp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(temp_name)
        raise


def _known_operations() -> list[str] | None:
    """Keys of DEFAULT_PERSISTED_QUERIES, or None if the package isn't importable."""
    try:
        from texas_grocery_mcp.clients.graphql import DEFAULT_PERSISTED_QUERIES
    except Exception:  # noqa: BLE001 — package missing or failing to import
        return None
    return list(DEFAULT_PERSISTED_QUERIES)


async def _wait_for_enter() -> None:
    """Wait for Enter without blocking the event loop that delivers request events.

    The read runs in a daemon thread so Ctrl-C still exits promptly.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def _finish() -> None:
        if not done.done():
            done.set_result(None)

    def _read_line() -> None:
        try:
            sys.stdin.readline()
        finally:
            loop.call_soon_threadsafe(_finish)

    threading.Thread(target=_read_line, daemon=True).start()
    await done


def _report_hashes(
    path: Path,
    existing: dict[str, str],
    captured: dict[str, str],
    changed: dict[str, str],
    wrote: bool,
) -> None:
    if not captured:
        print(f"no persisted-query hashes captured; {path} left unchanged")
    else:
        action = "wrote" if wrote else "unchanged:"
        print(f"{action} {path}")
        print(f"  captured {len(captured)} operation(s):")
        for op in sorted(captured):
            if op not in changed:
                status = "unchanged"
            elif op in existing:
                status = "updated"
            else:
                status = "new"
            print(f"    {op:<32} {status:<9} {captured[op]}")

    known = _known_operations()
    if known is None:
        print("  (couldn't import texas_grocery_mcp to list missing operations; "
              "run this script with `uv run` from the repo)")
        return
    missing = [op for op in known if op not in captured]
    if not missing:
        print("  every DEFAULT_PERSISTED_QUERIES operation was captured")
        return
    print("  DEFAULT_PERSISTED_QUERIES operations not captured this run:")
    for op in missing:
        prior = " (an older override is still in the file)" if op in existing else ""
        hint = OPERATION_HINTS.get(op)
        hint_text = f" — to capture: {hint}" if hint else ""
        print(f"    {op}{prior}{hint_text}")


@dataclass
class CaptureResult:
    """Everything read from Chrome. Nothing is written until capture returns."""

    state: dict[str, Any]
    user_agent: str | None
    hashes: dict[str, str] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)


def _parse_ops(value: str | None) -> frozenset[str]:
    return frozenset(op.strip() for op in (value or "").split(",") if op.strip())


async def _capture(args: argparse.Namespace) -> CaptureResult:
    """Attach to Chrome, record hashes until Enter, then read the session.

    Only reads — the caller writes files after this returns, so a Ctrl-C at
    any point in here leaves every output file untouched.
    """
    from playwright.async_api import async_playwright

    captured: dict[str, str] = {}
    dump_ops = _parse_ops(args.dump_ops)
    calls: list[dict[str, Any]] = []

    def on_request(request: Request) -> None:
        try:
            post_data = request.post_data
        except Exception:  # noqa: BLE001 — e.g. a non-UTF-8 body; never crash the listener
            return
        for op, sha in extract_persisted_hashes(request.method, request.url, post_data).items():
            if op not in captured:
                print(f"  + {op}", flush=True)
            captured[op] = sha

    async def on_response(response: Response) -> None:
        request = response.request
        try:
            post_data = request.post_data
            if not post_data:
                return
            if "*" not in dump_ops and not any(op in post_data for op in dump_ops):
                return
            body = await response.json()
        except Exception:  # noqa: BLE001 — non-JSON body / page gone; never crash the listener
            return
        for call in pair_operation_calls(request.method, request.url, post_data, body, dump_ops):
            calls.append(call)
            print(f"  * recorded {call['operationName']} request + response", flush=True)

    def watch(page: Page) -> None:
        page.on("request", on_request)
        if dump_ops:
            page.on("response", on_response)

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(args.cdp_url)
        if not browser.contexts:
            sys.exit("no browser contexts on the CDP endpoint — is Chrome running with "
                     "--remote-debugging-port?")
        ctx = browser.contexts[0]

        # Every page already open, plus any tab opened while we wait.
        for page in ctx.pages:
            watch(page)
        ctx.on("page", watch)

        print(HASHES_PROMPT, flush=True)
        await _wait_for_enter()

        if not browser.is_connected():
            sys.exit("Chrome disconnected before the capture finished; nothing was written.")

        # cookies come back here; origins (localStorage) is empty over CDP.
        state: dict[str, Any] = dict(await ctx.storage_state())

        # Collect localStorage + the browser User-Agent from the live page(s).
        origins: dict[str, list[dict[str, str]]] = {}
        user_agent: str | None = None
        for page in ctx.pages:
            if args.origin_filter and args.origin_filter not in page.url:
                continue
            try:
                origin = await page.evaluate("() => location.origin")
                if user_agent is None:
                    user_agent = await page.evaluate("() => navigator.userAgent")
                entries = await page.evaluate(
                    "() => Object.entries(window.localStorage)"
                    ".map(([name, value]) => ({ name, value }))"
                )
            except Exception:  # noqa: BLE001 — page navigated away / closed mid-read
                continue
            if entries:
                origins[origin] = entries
        if origins:
            state["origins"] = [
                {"origin": o, "localStorage": ls} for o, ls in origins.items()
            ]

        # Disconnects from Chrome; it does not close the browser you started.
        await browser.close()

    return CaptureResult(
        state=state, user_agent=user_agent, hashes=dict(captured), calls=list(calls)
    )


def _write_session(args: argparse.Namespace, out_path: Path, result: CaptureResult) -> None:
    state = result.state
    write_private_json(out_path, state)

    # Write the captured browser's User-Agent next to auth.json. The MCP's
    # refresh browser + httpx API client read this so their UA matches the
    # captured session — HEB's Incapsula binds the reese84 token to the UA
    # and refuses to renew it for a mismatched browser (token freezes).
    if result.user_agent:
        ua_path = out_path.resolve().parent / "browser_ua.txt"
        ua_path.write_text(result.user_agent, encoding="utf-8")
        print(f"wrote {ua_path}\n  UA: {result.user_agent}")

    cookies = state.get("cookies", [])
    flt = args.origin_filter or ""
    matched = [c for c in cookies if flt in c.get("domain", "")]
    ls_keys = [i["name"] for o in state.get("origins", []) for i in o["localStorage"]]
    print(f"wrote {out_path}")
    print(f"  cookies={len(cookies)} matching-domain={len(matched)}")
    print(f"  origins={[o['origin'] for o in state.get('origins', [])]}")
    print(f"  localStorage keys={ls_keys}")
    if not matched:
        print("WARNING: no cookies matched the origin filter — are you logged in "
              "in the remote-debugging Chrome?", file=sys.stderr)
    if "reese84" not in ls_keys:
        print("WARNING: no reese84 localStorage token captured — the session may be "
              "rejected by HEB's anti-bot. Make sure a heb.com page is open.",
              file=sys.stderr)


CANCELLED_MESSAGE = (
    "\nCancelled; nothing written. "
    "Run it again and press Enter (not Ctrl-C) to finish and save."
)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--cdp-url",
        default="http://localhost:9222",
        help="DevTools endpoint of the Chrome started with "
        "--remote-debugging-port (default %(default)s)",
    )
    ap.add_argument("--out", required=True, help="output storageState JSON path (your auth.json)")
    ap.add_argument(
        "--hashes-out",
        default=None,
        help=f"hash overrides JSON to merge captured persisted-query hashes into "
        f"(default: {HASH_OVERRIDES_FILENAME} next to --out)",
    )
    ap.add_argument(
        "--dump-ops",
        default=None,
        metavar="OP[,OP...]",
        help="also save the full request variables and response of these GraphQL "
        "operations (comma-separated; '*' for all), for adapting the client when HEB "
        "changes one",
    )
    ap.add_argument(
        "--dump-out",
        default=None,
        help=f"where --dump-ops writes (default: {OP_DUMP_FILENAME} next to --out; "
        "written mode 0600)",
    )
    ap.add_argument(
        "--origin-filter",
        default="heb.com",
        help="only capture localStorage for open pages whose URL contains this "
        "substring (default %(default)s)",
    )
    args = ap.parse_args()

    try:
        import playwright  # noqa: F401
    except ImportError:
        sys.exit(
            "playwright is not installed. Install it with:\n"
            "  pip install playwright\n"
            "(no 'playwright install' needed — this attaches to your running Chrome)"
        )

    out_path = Path(args.out).expanduser()
    hashes_path = (
        Path(args.hashes_out).expanduser() if args.hashes_out else default_hashes_path(out_path)
    )

    # Fail before the interactive part if the overrides file can't be merged into.
    try:
        existing = load_hash_overrides(hashes_path)
    except ValueError as e:
        sys.exit(f"{hashes_path} is not a valid hash overrides file ({e}). "
                 "Fix or move it, or pass a different --hashes-out.")

    try:
        result = asyncio.run(_capture(args))
    except KeyboardInterrupt:
        print(CANCELLED_MESSAGE, file=sys.stderr)
        sys.exit(130)  # conventional exit status for SIGINT

    _write_session(args, out_path, result)

    merged, changed = merge_hash_overrides(existing, result.hashes)
    wrote = bool(changed)
    if wrote:
        write_hash_overrides(hashes_path, merged)
    _report_hashes(hashes_path, existing, result.hashes, changed, wrote)

    dump_ops = _parse_ops(args.dump_ops)
    if dump_ops:
        dump_path = (
            Path(args.dump_out).expanduser()
            if args.dump_out
            else out_path.resolve().parent / OP_DUMP_FILENAME
        )
        write_private_json(dump_path, result.calls)
        seen = sorted({c["operationName"] for c in result.calls})
        print(f"wrote {dump_path}: {len(result.calls)} call(s) of {seen or 'none'}")
        if missing := sorted(dump_ops - set(seen) - {"*"}):
            print(f"  not seen: {', '.join(missing)}")


if __name__ == "__main__":
    main()
