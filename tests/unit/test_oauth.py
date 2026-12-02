"""Tests for the mobile OAuth helpers (auth/oauth.py) and scripts/oauth_login.py."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from texas_grocery_mcp.auth import oauth


class TestParseRedirect:
    def test_full_redirect_with_matching_state(self) -> None:
        url = "com.heb.myheb://oauth2redirect?code=abc123&state=S1"
        assert oauth.parse_redirect(url, expected_state="S1") == "abc123"

    def test_state_mismatch_is_rejected(self) -> None:
        url = "com.heb.myheb://oauth2redirect?code=abc123&state=OTHER"
        with pytest.raises(oauth.OAuthError, match="state"):
            oauth.parse_redirect(url, expected_state="S1")

    def test_idp_error_is_reported(self) -> None:
        url = "com.heb.myheb://oauth2redirect?error=access_denied&error_description=nope"
        with pytest.raises(oauth.OAuthError, match="access_denied nope"):
            oauth.parse_redirect(url, expected_state="S1")

    def test_missing_code(self) -> None:
        with pytest.raises(oauth.OAuthError, match="no 'code'"):
            oauth.parse_redirect("com.heb.myheb://oauth2redirect?state=S1")

    def test_bare_code_and_whitespace(self) -> None:
        assert oauth.parse_redirect("  abc123\n", expected_state="S1") == "abc123"

    def test_empty(self) -> None:
        with pytest.raises(oauth.OAuthError):
            oauth.parse_redirect("   ")


def test_build_auth_url_carries_pkce_and_state() -> None:
    ctx = oauth.create_oauth_context()
    query = parse_qs(urlsplit(oauth.build_auth_url(ctx, prompt="login")).query)
    assert query["code_challenge"] == [ctx.code_challenge]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == [ctx.state]
    assert query["redirect_uri"] == [oauth.REDIRECT_URI]
    assert query["prompt"] == ["login"]
    assert oauth.create_pkce_challenge(ctx.code_verifier) == ctx.code_challenge


def test_stamp_tokens() -> None:
    tokens = oauth.stamp_tokens({"access_token": "a", "expires_in": 600}, now=1_000_000.0)
    assert tokens["obtained_at"] == 1_000_000.0
    assert tokens["expires_at"] == "1970-01-12T13:56:40Z"  # 1_000_600 s
    assert oauth._expires_at_epoch(tokens) == pytest.approx(1_000_600.0)


def _write_tokens(auth_dir: Path, *, expired: bool, refresh: str = "r1") -> None:
    tokens = {"access_token": "old", "refresh_token": refresh, "expires_in": 1800}
    oauth.stamp_tokens(tokens, now=time.time() - (3600 if expired else 0))
    oauth.save_tokens(auth_dir, tokens)


class TestEnsureAccessToken:
    def test_fresh_token_is_used_without_refresh(self, tmp_path, monkeypatch) -> None:
        _write_tokens(tmp_path, expired=False)
        monkeypatch.setattr(oauth, "refresh_tokens", lambda rt: pytest.fail("refreshed"))
        assert oauth.ensure_access_token(tmp_path) == "old"

    def test_expired_token_refreshes_and_saves_rotated_refresh_token(
        self, tmp_path, monkeypatch
    ) -> None:
        _write_tokens(tmp_path, expired=True)
        monkeypatch.setattr(
            oauth,
            "refresh_tokens",
            lambda rt: {"access_token": "new", "refresh_token": "r2", "expires_in": 900},
        )

        assert oauth.ensure_access_token(tmp_path) == "new"

        saved = json.loads(oauth.tokens_path(tmp_path).read_text())
        assert saved["refresh_token"] == "r2"
        assert oauth._expires_at_epoch(saved) == pytest.approx(time.time() + 900, abs=5)

    def test_concurrent_refreshes_use_the_refresh_token_once(self, tmp_path, monkeypatch) -> None:
        """Two server processes share tokens.json; HEB rotates the refresh token.

        Refreshing with an already-used refresh token can get the session
        revoked, so only one caller may refresh; the rest must reuse its result.
        """
        _write_tokens(tmp_path, expired=True)
        calls: list[str] = []

        def slow_refresh(rt: str) -> dict[str, object]:
            calls.append(rt)
            time.sleep(0.2)  # wide window for a second caller to slip in
            return {"access_token": "new", "refresh_token": "r2", "expires_in": 1800}

        monkeypatch.setattr(oauth, "refresh_tokens", slow_refresh)
        results: list[str | None] = []
        threads = [
            threading.Thread(target=lambda: results.append(oauth.ensure_access_token(tmp_path)))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert calls == ["r1"]
        assert results == ["new"] * 8

    def test_failed_refresh_falls_back_to_old_token(self, tmp_path, monkeypatch) -> None:
        _write_tokens(tmp_path, expired=True)

        def boom(rt: str) -> dict[str, object]:
            raise oauth.OAuthError("invalid_grant")

        monkeypatch.setattr(oauth, "refresh_tokens", boom)
        assert oauth.ensure_access_token(tmp_path) == "old"

    def test_no_tokens(self, tmp_path) -> None:
        assert oauth.ensure_access_token(tmp_path) is None


def _load_login_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "oauth_login.py"
    spec = importlib.util.spec_from_file_location("oauth_login", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestLoginScriptMain:
    """scripts/oauth_login.py end to end, with the browser and HEB's token endpoint faked."""

    @pytest.fixture
    def script(self, monkeypatch):
        script = _load_login_script()
        ctx = oauth.OAuthContext(
            code_verifier="verifier", code_challenge="challenge", state="STATE", nonce="n"
        )
        monkeypatch.setattr(oauth, "create_oauth_context", lambda: ctx)
        exchanged: list[tuple[str, str]] = []

        def fake_exchange(code: str, verifier: str) -> dict[str, object]:
            exchanged.append((code, verifier))
            return {"access_token": "acc", "refresh_token": "ref", "expires_in": 1800}

        monkeypatch.setattr(oauth, "exchange_code", fake_exchange)
        script.exchanged = exchanged
        return script

    def _run(self, script, monkeypatch, tmp_path, redirect: str) -> None:
        async def fake_capture(cdp_url: str, start_url: str, timeout_s: float) -> str:
            assert "state=STATE" in start_url and "code_challenge=challenge" in start_url
            return redirect

        monkeypatch.setattr(script, "capture_redirect", fake_capture)
        monkeypatch.setattr("sys.argv", ["oauth_login.py", "--auth-dir", str(tmp_path)])
        script.main()

    def test_writes_private_stamped_tokens(self, script, monkeypatch, tmp_path) -> None:
        self._run(
            script, monkeypatch, tmp_path, "com.heb.myheb://oauth2redirect?code=C1&state=STATE"
        )

        assert script.exchanged == [("C1", "verifier")]
        path = oauth.tokens_path(tmp_path)
        saved = json.loads(path.read_text())
        assert saved["access_token"] == "acc" and saved["refresh_token"] == "ref"
        assert oauth._expires_at_epoch(saved) == pytest.approx(time.time() + 1800, abs=5)
        assert path.stat().st_mode & 0o777 == 0o600
        assert oauth.load_tokens(tmp_path) is not None  # what the server checks

    def test_foreign_redirect_writes_nothing(self, script, monkeypatch, tmp_path) -> None:
        with pytest.raises(SystemExit, match="state"):
            self._run(
                script, monkeypatch, tmp_path, "com.heb.myheb://oauth2redirect?code=C1&state=X"
            )
        assert script.exchanged == []
        assert not oauth.tokens_path(tmp_path).exists()


def test_login_script_spots_the_app_link_redirect() -> None:
    script = _load_login_script()
    assert oauth.REDIRECT_URI.startswith(script.REDIRECT_PREFIX)
    link = "com.heb.myheb://oauth2redirect?code=c&state=s"
    assert script.redirect_from(link, None) == link
    assert script.redirect_from("https://accounts.heb.com/x", link) == link
    assert script.redirect_from("https://accounts.heb.com/x", None) is None
    assert script.redirect_from(None, "https://www.heb.com/") is None
