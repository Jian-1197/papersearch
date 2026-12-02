"""Unit tests for shared core utilities, Store.gc, download policy, and refactored subpackages."""

from __future__ import annotations

import gzip
import io
import json
import os
import tarfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import requests

from paperx.cli import app
from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK
from paperx.core.config import ENV_HOME
from paperx.core.dates import (
    date_sort_key,
    extract_year_from_text,
    iso_date,
    parse_date_parts,
    parse_epoch_ms,
    parse_publication_date,
    parse_ymd,
)
from paperx.core.health import SourceHealth
from paperx.core.http import (
    RetryPolicy,
    configure_session,
    without_session_auth,
)
from paperx.core.ids import parse_id
from paperx.core.io import (
    ArchiveError,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    chunk_text,
    detect_format,
    format_bytes,
    is_unsafe_member,
    safe_extract_archive,
)
from paperx.core.ratelimit import GateTimeout
from paperx.core.store import PDF, Store
from paperx.fetch.download import download_to_tempfile
from paperx.fetch.errors import FetchFailed, NotAvailable
from paperx.resolve.models import ResolutionRecord, UpgradeOutcome
from paperx.sources import SearchResult, normalize_graph_identifier


def _make_targz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class TestCoreIO:
    def test_atomic_writes_preserve_existing_on_replace_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target_bytes = tmp_path / "data.bin"
        atomic_write_bytes(target_bytes, b"\x00\x01ok")
        assert target_bytes.read_bytes() == b"\x00\x01ok"

        target_text = tmp_path / "notes.txt"
        atomic_write_text(target_text, "héllo\n", newline="\n")
        assert target_text.read_text(encoding="utf-8") == "héllo\n"

        target_json = tmp_path / "sub" / "state.json"
        atomic_write_json(target_json, {"中文": 1}, trailing_newline=True)
        raw = target_json.read_text(encoding="utf-8")
        assert raw.endswith("\n")
        assert json.loads(raw) == {"中文": 1}

        def fail_replace(_src: Any, _dst: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            atomic_write_json(target_json, {"中文": 2})

        assert json.loads(target_json.read_text(encoding="utf-8")) == {"中文": 1}
        assert list(target_json.parent.glob("*.part")) == []

    def test_detect_format_and_format_bytes(self, tmp_path: Path) -> None:
        cases = [
            ("doc.pdf", b"%PDF-1.7\n", "pdf"),
            ("arc.gz", b"\x1f\x8b\x08\x00", "gzip"),
            ("pkg.zip", b"PK\x03\x04rest", "zip"),
            ("page.html", b"  <!DOCTYPE html><html>", "html"),
            ("plain.txt", b"just ascii", "unknown"),
        ]
        for name, content, expected in cases:
            p = tmp_path / name
            p.write_bytes(content)
            assert detect_format(p) == expected

        assert format_bytes(-5) == "0 B"
        assert format_bytes(512) == "512 B"
        assert format_bytes(1536) == "1.5 KB"
        assert format_bytes(3 * 1024 * 1024) == "3.0 MB"
        assert format_bytes(2 * 1024 * 1024 * 1024) == "2.0 GB"

    def test_is_unsafe_member_and_safe_extract_archive(self, tmp_path: Path) -> None:
        for unsafe in ("", "../etc/passwd", "/abs/path", "sub/../../up", r"C:\win", r"\\server\share"):
            assert is_unsafe_member(unsafe) is True
        assert is_unsafe_member("sections/intro.tex") is False

        arc = tmp_path / "pkg.tar.gz"
        arc.write_bytes(
            _make_targz(
                {
                    "../escape.txt": b"bad",
                    "/abs.txt": b"bad",
                    "main.tex": b"\\begin{document}",
                    "sections/a.tex": b"hello",
                }
            )
        )
        dest = tmp_path / "out"
        written = safe_extract_archive(arc, dest)
        assert sorted(written) == ["main.tex", "sections/a.tex"]
        assert (dest / "main.tex").read_text(encoding="utf-8") == "\\begin{document}"
        assert not (tmp_path / "escape.txt").exists()

        gz_single = tmp_path / "single.gz"
        gz_single.write_bytes(gzip.compress(b"single tex body"))
        gz_dest = tmp_path / "gz_out"
        assert safe_extract_archive(gz_single, gz_dest, single_gzip_name="paper.tex") == ["paper.tex"]
        assert (gz_dest / "paper.tex").read_bytes() == b"single tex body"

        pdf_file = tmp_path / "not_tex.tar.gz"
        pdf_file.write_bytes(b"%PDF-1.5\n")
        with pytest.raises(ArchiveError, match="PDF"):
            safe_extract_archive(pdf_file, tmp_path / "fail_pdf")

        html_file = tmp_path / "err.html"
        html_file.write_bytes(b"<html><body>oops</body></html>")
        with pytest.raises(ArchiveError, match="html"):
            safe_extract_archive(html_file, tmp_path / "fail_html")

    def test_chunk_text_prefers_natural_breaks(self) -> None:
        text = "First para.\n\nSecond para. Third sentence. End"
        chunk, nxt = chunk_text(text, start=0, max_chars=25)
        assert chunk == "First para.\n\n"
        assert text[nxt:].startswith("Second")

        with pytest.raises(ValueError, match="positive"):
            chunk_text(text, max_chars=0)


class TestCoreDates:
    def test_date_helpers_and_precision(self) -> None:
        assert iso_date(None) == ""
        assert iso_date(date(2024, 5, 6)) == "2024-05-06"
        assert extract_year_from_text("Proceedings of ICML 2023 Spotlight") == 2023
        assert extract_year_from_text("undated") is None

        assert parse_ymd(2024, 3, 9) == (datetime(2024, 3, 9), "2024-03-09")
        assert parse_ymd(2024, 3) == (datetime(2024, 3, 1), "2024-03")
        assert parse_ymd(2024) == (datetime(2024, 1, 1), "2024")
        assert parse_ymd(True) == (None, "")

        assert parse_date_parts([[2022, 11]]) == (datetime(2022, 11, 1), "2022-11")
        assert parse_date_parts([]) == (None, "")

        ts = parse_epoch_ms(1_700_000_000_000)
        assert ts is not None and ts.year == 2023 and ts.tzinfo == timezone.utc
        assert parse_epoch_ms(False) is None

        dt, prec = parse_publication_date("2024-07-01T12:30:00Z")
        assert prec == "2024-07-01" and dt is not None and dt.tzinfo == timezone.utc
        assert parse_publication_date("not-a-date", year_hint=2021) == (datetime(2021, 1, 1), "2021")

        keys = [
            date_sort_key(None),
            date_sort_key(date(2020, 1, 1)),
            date_sort_key(datetime(2024, 1, 1, tzinfo=timezone.utc)),
            date_sort_key("2025-02"),
        ]
        assert keys == sorted(keys)


class TestCoreHttpAndStoreGc:
    def test_configure_session_and_without_session_auth(self) -> None:
        session = requests.Session()
        configure_session(session, email="dev@example.org", accept="application/json", headers={"X-Test": "1"})
        assert "mailto:dev@example.org" in session.headers["User-Agent"]
        assert session.headers["Accept"] == "application/json"
        assert session.headers["X-Test"] == "1"

        session.headers["Authorization"] = "Bearer secret"
        with pytest.raises(RuntimeError):
            with without_session_auth(session):
                assert "Authorization" not in session.headers
                raise RuntimeError("boom")
        assert session.headers["Authorization"] == "Bearer secret"

        policy = RetryPolicy(backoff_initial=2.0, backoff_maximum=8.0, backoff_jitter=0.0)
        assert policy.backoff_for(0) == 2.0
        assert policy.backoff_for(1) == 4.0
        assert policy.backoff_for(5) == 8.0
        assert policy.backoff_for(0, retry_after_seconds=6.5) == 6.5

    def test_store_gc_keeps_referenced_and_cleans_orphans(self, tmp_path: Path) -> None:
        store = Store(tmp_path / "store")
        live = store.put_bytes(b"live pdf payload", kind=PDF)
        orphan = store.put_bytes(b"orphan pdf payload", kind=PDF)
        store.bind(parse_id("1706.03762"), PDF, live, source="arxiv")

        orphan_path = Path(orphan.path)
        tmp_dot_file = orphan_path.parent / ".staging.part"
        tmp_dot_file.write_bytes(b"temp")

        preview = store.gc(dry_run=True)
        assert preview["dry_run"] is True
        assert preview["referenced"] == 1
        assert preview["orphans"] == 1
        assert preview["removed"] == 0
        assert preview["bytes"] == len(b"orphan pdf payload")
        assert orphan_path.exists()

        executed = store.gc(dry_run=False)
        assert executed["dry_run"] is False
        assert executed["orphans"] == 1
        assert executed["removed"] == 1
        assert not orphan_path.exists()
        assert Path(live.path).exists()
        assert tmp_dot_file.exists()


class TestDownloadAndSourcesAndCli:
    def test_download_respects_limiter_timeout_and_retry_after(self, tmp_path: Path) -> None:
        class _BlockingLimiter:
            def slot(self, *, timeout: float | None = None):
                class _Ctx:
                    def __enter__(self_ctx):
                        raise GateTimeout(f"blocked ({timeout})")

                    def __exit__(self_ctx, *_args):
                        return False

                return _Ctx()

        with pytest.raises(FetchFailed) as exc_info:
            download_to_tempfile(
                requests.Session(),
                "https://example.org/paper.pdf",
                dest_dir=tmp_path,
                attempts=1,
                deadline=5.0,
                limiter=_BlockingLimiter(),  # type: ignore[arg-type]
            )
        assert exc_info.value.kind == "timeout"
        assert "rate limit gate timed out" in str(exc_info.value)

        class _FakeResp:
            def __init__(self, status_code: int, body: bytes = b"", headers: dict[str, str] | None = None):
                self.status_code = status_code
                self._body = body
                self.headers = headers or {}
                self.closed = False

            def iter_content(self, chunk_size: int = 65536):
                if self._body:
                    yield self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *_args: Any) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class _StubSession:
            def __init__(self, responses: list[_FakeResp]) -> None:
                self._responses = list(responses)
                self.calls = 0

            def get(self, *_args, **_kwargs):
                self.calls += 1
                return self._responses.pop(0)

        slept: list[float] = []
        session = _StubSession(
            [
                _FakeResp(503, headers={"Retry-After": "45"}),
                _FakeResp(200, body=b"%PDF-1.4\nok", headers={"Content-Type": "application/pdf"}),
            ]
        )
        res = download_to_tempfile(
            session,  # type: ignore[arg-type]
            "https://example.org/paper.pdf",
            dest_dir=tmp_path,
            attempts=2,
            deadline=120.0,
            expect_pdf=True,
            sleep=slept.append,
        )
        assert res.attempts == 2
        assert slept == [30.0]
        assert Path(res.path).read_bytes() == b"%PDF-1.4\nok"
        Path(res.path).unlink()

        with pytest.raises(NotAvailable):
            download_to_tempfile(
                _StubSession([_FakeResp(404)]),  # type: ignore[arg-type]
                "https://example.org/missing.pdf",
                dest_dir=tmp_path,
            )

        with pytest.raises(FetchFailed) as quota_exc:
            download_to_tempfile(
                _StubSession([_FakeResp(429, headers={"Retry-After": "600"})]),  # type: ignore[arg-type]
                "https://example.org/quota.pdf",
                dest_dir=tmp_path,
            )
        assert quota_exc.value.kind == "quota"

    def test_search_result_derived_health_and_graph_id(self) -> None:
        sr = SearchResult(
            papers=[],
            query="q",
            health={
                "arxiv": SourceHealth.ok("arxiv", 2),
                "core": SourceHealth.from_error("core", message="HTTP 503"),
            },
        )
        assert sr.ok is False
        assert sr.per_source == {"arxiv": 2, "core": 0}
        assert sr.errors == {"core": "HTTP 503"}
        assert sr.failed_sources == ("core",)
        assert "arxiv" not in sr.source_status
        assert sr.source_status["core"]["kind"] == "http_5xx"

        assert normalize_graph_identifier("1706.03762v7")[0] == "10.48550/arXiv.1706.03762"
        assert normalize_graph_identifier("W2741809807") == ("W2741809807", "")

        assert ResolutionRecord.__name__ == "ResolutionRecord"
        assert UpgradeOutcome().had_error is False

    def test_cli_watch_remove_and_store_gc_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv(ENV_HOME, str(tmp_path))

        assert app.main(["watch", "add", "flash attention", "--json"]) == EXIT_OK
        capsys.readouterr()

        assert app.main(["watch", "remove", "flash attention", "--json"]) == EXIT_OK
        removed = json.loads(capsys.readouterr().out)
        assert removed == {"removed": "flash attention"}

        assert app.main(["watch", "remove", "flash attention", "--json"]) == EXIT_NOT_FOUND
        capsys.readouterr()

        store = Store.from_settings()
        live = store.put_bytes(b"kept", kind=PDF)
        orphan = store.put_bytes(b"dead", kind=PDF)
        store.bind(parse_id("1706.03762"), PDF, live)

        assert app.main(["store", "gc", "--json"]) == EXIT_OK
        dry = json.loads(capsys.readouterr().out)
        assert dry["dry_run"] is True and dry["orphans"] == 1
        assert Path(orphan.path).exists()

        assert app.main(["store", "gc", "--yes", "--json"]) == EXIT_OK
        real = json.loads(capsys.readouterr().out)
        assert real["dry_run"] is False and real["removed"] == 1
        assert not Path(orphan.path).exists()
