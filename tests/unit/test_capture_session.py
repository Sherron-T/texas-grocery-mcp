"""Tests for the pure hash helpers in scripts/capture_session.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from texas_grocery_mcp.clients.graphql import HashStore

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "capture_session.py"
GRAPHQL_URL = "https://www.heb.com/graphql"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("capture_session", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves annotations through sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cs = _load_script()


def _op(name: str | None, sha: str | None) -> dict[str, object]:
    body: dict[str, object] = {"variables": {}}
    if name is not None:
        body["operationName"] = name
    if sha is not None:
        body["extensions"] = {"persistedQuery": {"version": 1, "sha256Hash": sha}}
    return body


class TestExtractPersistedHashes:
    def test_single_operation(self) -> None:
        body = json.dumps(_op("cartEstimated", "abc123"))
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {
            "cartEstimated": "abc123"
        }

    def test_batched_array(self) -> None:
        body = json.dumps(
            [_op("StoreSearch", "s1"), _op("SelectPickupFulfillment", "s2")]
        )
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {
            "StoreSearch": "s1",
            "SelectPickupFulfillment": "s2",
        }

    def test_batch_skips_incomplete_and_non_object_entries(self) -> None:
        body = json.dumps(
            [
                _op("cartEstimated", "good"),
                _op("NoHash", None),
                _op(None, "orphan-hash"),
                _op("", "empty-name"),
                _op("EmptyHash", ""),
                {"operationName": "BadExt", "extensions": "nope"},
                {"operationName": "BadPQ", "extensions": {"persistedQuery": ["x"]}},
                "a string",
                None,
                42,
            ]
        )
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {
            "cartEstimated": "good"
        }

    def test_full_query_without_persisted_hash_is_ignored(self) -> None:
        body = json.dumps({"operationName": "Foo", "query": "query Foo { x }"})
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {}

    def test_bytes_body(self) -> None:
        body = json.dumps(_op("CouponClip", "c1")).encode()
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {"CouponClip": "c1"}

    @pytest.mark.parametrize("body", [None, "", b"", "not json", "{", b"\xff\xfe"])
    def test_empty_or_malformed_body(self, body: str | bytes | None) -> None:
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {}

    @pytest.mark.parametrize("body", ["null", "42", '"str"', "true"])
    def test_json_scalars(self, body: str) -> None:
        assert cs.extract_persisted_hashes("POST", GRAPHQL_URL, body) == {}

    def test_ignores_non_post(self) -> None:
        body = json.dumps(_op("cartEstimated", "abc"))
        assert cs.extract_persisted_hashes("GET", GRAPHQL_URL, body) == {}

    def test_method_is_case_insensitive(self) -> None:
        body = json.dumps(_op("cartEstimated", "abc"))
        assert cs.extract_persisted_hashes("post", GRAPHQL_URL, body) == {"cartEstimated": "abc"}

    def test_ignores_non_graphql_url(self) -> None:
        body = json.dumps(_op("cartEstimated", "abc"))
        assert cs.extract_persisted_hashes("POST", "https://www.heb.com/api/x", body) == {}

    def test_graphql_url_match_is_case_insensitive(self) -> None:
        body = json.dumps(_op("cartEstimated", "abc"))
        url = "https://www.heb.com/GraphQL?x=1"
        assert cs.extract_persisted_hashes("POST", url, body) == {"cartEstimated": "abc"}


class TestPairOperationCalls:
    OPS = frozenset({"StorePickerSearch"})

    def test_single_request_pairs_with_whole_response(self) -> None:
        req = _op("StorePickerSearch", "h1")
        req["variables"] = {"address": "75454"}
        resp = {"data": {"stores": [1, 2]}}

        calls = cs.pair_operation_calls("POST", GRAPHQL_URL, json.dumps(req), resp, self.OPS)

        assert calls == [
            {
                "operationName": "StorePickerSearch",
                "sha256Hash": "h1",
                "variables": {"address": "75454"},
                "response": resp,
            }
        ]

    def test_batched_request_pairs_by_position(self) -> None:
        req = [_op("cartEstimated", "a"), _op("StorePickerSearch", "b")]
        resp = [{"data": "cart"}, {"data": "stores"}]

        calls = cs.pair_operation_calls("POST", GRAPHQL_URL, json.dumps(req), resp, self.OPS)

        assert [c["response"] for c in calls] == [{"data": "stores"}]

    def test_single_entry_batch_with_array_response(self) -> None:
        req = [_op("StorePickerSearch", "b")]
        resp = [{"data": "stores"}]

        calls = cs.pair_operation_calls("POST", GRAPHQL_URL, json.dumps(req), resp, self.OPS)

        assert calls[0]["response"] == {"data": "stores"}

    def test_short_batched_response_gives_none(self) -> None:
        req = [_op("cartEstimated", "a"), _op("StorePickerSearch", "b")]

        calls = cs.pair_operation_calls(
            "POST", GRAPHQL_URL, json.dumps(req), [{"data": "cart"}], self.OPS
        )

        assert calls[0]["response"] is None

    def test_other_ops_and_non_graphql_ignored(self) -> None:
        body = json.dumps(_op("cartEstimated", "a"))
        assert cs.pair_operation_calls("POST", GRAPHQL_URL, body, {}, self.OPS) == []
        body = json.dumps(_op("StorePickerSearch", "b"))
        assert cs.pair_operation_calls("GET", GRAPHQL_URL, body, {}, self.OPS) == []
        assert cs.pair_operation_calls("POST", "https://x/api", body, {}, self.OPS) == []

    def test_star_records_every_named_op(self) -> None:
        req = [_op("cartItemV2", "a"), _op("CouponClip", "b"), {"variables": {}}]
        resp = [{"data": 1}, {"data": 2}, {"data": 3}]

        calls = cs.pair_operation_calls(
            "POST", GRAPHQL_URL, json.dumps(req), resp, frozenset({"*"})
        )

        assert [(c["operationName"], c["response"]) for c in calls] == [
            ("cartItemV2", {"data": 1}),
            ("CouponClip", {"data": 2}),
        ]

    def test_parse_ops(self) -> None:
        assert cs._parse_ops(" A, B ,,") == frozenset({"A", "B"})
        assert cs._parse_ops(None) == frozenset()

    def test_write_private_json_is_owner_only(self, tmp_path: Path) -> None:
        path = tmp_path / "op_dump.json"
        path.write_text("old")
        path.chmod(0o644)

        cs.write_private_json(path, [{"a": 1}])

        assert json.loads(path.read_text()) == [{"a": 1}]
        assert path.stat().st_mode & 0o777 == 0o600


class TestHashOverridesFile:
    def test_default_path_is_next_to_out(self, tmp_path: Path) -> None:
        out = tmp_path / "auth" / "auth.json"
        assert cs.default_hashes_path(out) == (tmp_path / "auth" / "hash_overrides.json").resolve()

    def test_load_missing_file(self, tmp_path: Path) -> None:
        assert cs.load_hash_overrides(tmp_path / "nope.json") == {}

    def test_load_drops_non_string_entries(self, tmp_path: Path) -> None:
        path = tmp_path / "hash_overrides.json"
        path.write_text(json.dumps({"opA": "a", "opB": 1, "opC": None}))
        assert cs.load_hash_overrides(path) == {"opA": "a"}

    @pytest.mark.parametrize("content", ["[1, 2]", "{broken", '"str"'])
    def test_load_rejects_non_object(self, tmp_path: Path, content: str) -> None:
        path = tmp_path / "hash_overrides.json"
        path.write_text(content)
        with pytest.raises(ValueError):
            cs.load_hash_overrides(path)

    def test_merge_captured_wins_and_reports_changes(self) -> None:
        existing = {"keep": "k", "same": "s", "rotated": "old"}
        captured = {"same": "s", "rotated": "new", "added": "a"}

        merged, changed = cs.merge_hash_overrides(existing, captured)

        assert merged == {"keep": "k", "same": "s", "rotated": "new", "added": "a"}
        assert changed == {"rotated": "new", "added": "a"}

    def test_merge_nothing_captured(self) -> None:
        merged, changed = cs.merge_hash_overrides({"a": "1"}, {})
        assert merged == {"a": "1"}
        assert changed == {}

    def test_written_file_round_trips_through_hash_store(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "hash_overrides.json"
        defaults = {"cartEstimated": "stale", "StoreSearch": "stale2", "CouponClip": "cc"}
        merged, _ = cs.merge_hash_overrides(
            {"StoreSearch": "older"}, {"cartEstimated": "fresh", "StoreSearch": "fresh2"}
        )

        cs.write_hash_overrides(path, merged)

        assert json.loads(path.read_text()) == {"StoreSearch": "fresh2", "cartEstimated": "fresh"}
        store = HashStore(defaults, cache_path=path)
        assert store["cartEstimated"] == "fresh"
        assert store["StoreSearch"] == "fresh2"
        assert store["CouponClip"] == "cc"


class TestMain:
    """main() with the browser part faked out."""

    @pytest.fixture
    def paths(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        out = tmp_path / "auth.json"
        hashes = tmp_path / "hash_overrides.json"
        hashes.write_text(json.dumps({"CouponClip": "keep", "cartEstimated": "stale"}))
        monkeypatch.setattr("sys.argv", ["capture_session.py", "--out", str(out)])
        return out, hashes

    def test_ctrl_c_writes_nothing(
        self,
        paths: tuple[Path, Path],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        out, hashes = paths
        before = hashes.read_text()

        async def interrupted(args: object) -> object:
            raise KeyboardInterrupt

        monkeypatch.setattr(cs, "_capture", interrupted)

        with pytest.raises(SystemExit) as exc:
            cs.main()

        assert exc.value.code == 130
        err = capsys.readouterr().err
        assert "Cancelled; nothing written" in err
        assert "Traceback" not in err
        assert not out.exists()
        assert not (out.parent / "browser_ua.txt").exists()
        assert hashes.read_text() == before

    def test_enter_writes_session_and_merges_hashes(
        self, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out, hashes = paths

        async def finished(args: object) -> object:
            return cs.CaptureResult(
                state={"cookies": [{"name": "c", "domain": ".heb.com"}], "origins": []},
                user_agent="UA/1.0",
                hashes={"cartEstimated": "fresh", "StoreSearch": "new"},
            )

        monkeypatch.setattr(cs, "_capture", finished)

        cs.main()

        assert json.loads(out.read_text())["cookies"][0]["name"] == "c"
        assert out.stat().st_mode & 0o777 == 0o600  # session cookies: owner only
        assert not list(out.parent.glob(".auth.json.*.tmp"))  # atomic write left no temp
        assert (out.parent / "browser_ua.txt").read_text() == "UA/1.0"
        assert json.loads(hashes.read_text()) == {
            "CouponClip": "keep",
            "StoreSearch": "new",
            "cartEstimated": "fresh",
        }
        assert not (out.parent / "op_dump.json").exists()  # only with --dump-ops

    def test_dump_ops_writes_private_dump(
        self, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out, _ = paths
        monkeypatch.setattr(
            "sys.argv",
            ["capture_session.py", "--out", str(out), "--dump-ops", "StorePickerSearch"],
        )
        call = {"operationName": "StorePickerSearch", "variables": {}, "response": {"x": 1}}

        async def finished(args: object) -> object:
            return cs.CaptureResult(state={"cookies": []}, user_agent=None, calls=[call])

        monkeypatch.setattr(cs, "_capture", finished)

        cs.main()

        dump = out.parent / "op_dump.json"
        assert json.loads(dump.read_text()) == [call]
        assert dump.stat().st_mode & 0o777 == 0o600
