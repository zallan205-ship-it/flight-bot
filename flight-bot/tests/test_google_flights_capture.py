import io
import logging
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import Mock

import pytest

import diagnostics
import scrapers.google_flights as google_flights
from diagnostics import diagnostic_context
from diagnostics import context_snapshot


HTML = '<html><script class="ds:1">{"payload":[1,2,3]}</script></html>'
SECRET = '{"payload":["RESPONSE_SECRET"]}'


@pytest.fixture(autouse=True)
def reset_capture(monkeypatch):
    monkeypatch.delenv("FLIGHTBOT_CAPTURE_SEARCH_ID", raising=False)
    monkeypatch.delenv("FLIGHTBOT_CAPTURE_DIR", raising=False)


def _capture(html=HTML, *, search_id=42, operation="scheduled_search", leg="outbound"):
    with diagnostic_context(operation=operation, search_id=search_id, leg=leg):
        google_flights._capture_search_script(html)


def test_capture_disabled_without_environment_variable(tmp_path):
    _capture()
    assert list(tmp_path.iterdir()) == []


def test_capture_only_for_configured_search_id(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture(search_id=41)
    assert list(tmp_path.iterdir()) == []
    _capture(leg="outbound")
    _capture(leg="return")
    assert {p.name for p in tmp_path.iterdir()} == {
        "google-flights-42-outbound.json", "google-flights-42-return.json",
    }


def test_manual_search_does_not_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture(operation="manual_search", leg="outbound")
    _capture(operation="manual_search", leg="return")
    assert list(tmp_path.iterdir()) == []


def test_existing_files_are_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    existing = tmp_path / "google-flights-42-outbound.json"
    existing.write_text("keep")
    _capture()
    assert existing.read_text() == "keep"
    assert list(tmp_path.iterdir()) == [existing]


def test_existing_file_is_reported_separately_and_survives_memory_reset(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture()
    path = tmp_path / "google-flights-42-outbound.json"
    assert path.read_text() == '{"payload":[1,2,3]}'
    _capture(HTML.replace("1,2,3", "4,5,6"))
    assert path.read_text() == '{"payload":[1,2,3]}'


def test_outbound_and_return_capture_are_independent(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture(HTML.replace("1,2,3", "1,2,3"), leg="outbound")
    _capture(HTML.replace("1,2,3", "4,5,6"), leg="return")
    assert (tmp_path / "google-flights-42-outbound.json").read_text() == '{"payload":[1,2,3]}'
    assert (tmp_path / "google-flights-42-return.json").read_text() == '{"payload":[4,5,6]}'


def test_outbound_failure_does_not_prevent_return_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    original_link = google_flights.os.link

    def failing_outbound(source, destination, *args, **kwargs):
        if destination.endswith("-outbound.json"):
            raise OSError("outbound failed")
        return original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(google_flights.os, "link", failing_outbound)
    _capture(leg="outbound")
    _capture(leg="return")
    assert not (tmp_path / "google-flights-42-outbound.json").exists()
    assert (tmp_path / "google-flights-42-return.json").exists()


def test_existing_unsafe_directory_is_not_modified(tmp_path, monkeypatch):
    directory = tmp_path / "unsafe"
    directory.mkdir(mode=0o700)
    directory.chmod(0o755)
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(directory))
    _capture()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755
    assert list(directory.iterdir()) == []


def test_symlink_in_directory_path_is_rejected(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(alias))
    _capture()
    assert list(target.iterdir()) == []


def test_symlinked_ancestor_is_rejected(tmp_path, monkeypatch):
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    link_parent = tmp_path / "link"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    destination = real_parent / "private"
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(link_parent / "private"))
    _capture()
    assert not destination.exists()


def test_partial_write_removes_incomplete_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path / "private"))
    original_fdopen = google_flights.os.fdopen
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)

    class FailingWriter:
        def __init__(self, fd, *args, **kwargs):
            self.file = original_fdopen(fd, *args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.file.close()

        def write(self, data):
            self.file.write(data[:max(1, len(data) // 2)])
            self.file.flush()
            raise OSError(SECRET)

    monkeypatch.setattr(google_flights.os, "fdopen", FailingWriter)
    try:
        _capture()
    finally:
        logger.removeHandler(handler)
    private = tmp_path / "private"
    assert list(private.iterdir()) == []
    assert SECRET not in stream.getvalue()


def test_final_name_is_not_visible_until_write_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    started, continue_write = threading.Event(), threading.Event()
    original_fdopen = google_flights.os.fdopen

    class PausedWriter:
        def __init__(self, fd, *args, **kwargs):
            self.file = original_fdopen(fd, *args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.file.__exit__(*args)

        def write(self, data):
            started.set()
            assert continue_write.wait(timeout=5)
            return self.file.write(data)

    monkeypatch.setattr(google_flights.os, "fdopen", PausedWriter)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_capture)
        assert started.wait(timeout=5)
        assert not (tmp_path / "google-flights-42-outbound.json").exists()
        continue_write.set()
        future.result(timeout=5)
    assert (tmp_path / "google-flights-42-outbound.json").read_text() == '{"payload":[1,2,3]}'


def test_fdopen_failure_closes_descriptor_and_removes_temporary(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    opened = []
    original_open, original_close = google_flights.os.open, google_flights.os.close

    def track_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        if str(args[0]).endswith(".tmp"):
            opened.append(fd)
        return fd

    monkeypatch.setattr(google_flights.os, "open", track_open)
    monkeypatch.setattr(google_flights.os, "fdopen", lambda *_a, **_k: (_ for _ in ()).throw(OSError("fdopen failed")))
    _capture()
    assert opened
    with pytest.raises(OSError):
        original_close(opened[-1])
    assert list(tmp_path.iterdir()) == []


def test_publish_failure_removes_temporary(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(google_flights.os, "link", lambda *_a, **_k: (_ for _ in ()).throw(OSError("link failed")))
    _capture()
    assert list(tmp_path.iterdir()) == []


def test_temporary_name_collision_preserves_preexisting_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    temporary_name = ".capture-fixed.tmp"
    existing = tmp_path / temporary_name
    existing.write_text("preexisting temporary content")
    monkeypatch.setattr(google_flights.secrets, "token_hex", lambda _n: "fixed")

    _capture()

    assert existing.read_text() == "preexisting temporary content"
    assert list(tmp_path.iterdir()) == [existing]
    assert not (tmp_path / "google-flights-42-outbound.json").exists()


def test_publish_and_temporary_cleanup_failures_emit_both_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(google_flights.os, "link", lambda *_a, **_k: (_ for _ in ()).throw(OSError("sensitive publish detail")))
    monkeypatch.setattr(google_flights.os, "unlink", lambda *_a, **_k: (_ for _ in ()).throw(OSError("sensitive cleanup detail")))
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    try:
        _capture()
    finally:
        logger.removeHandler(handler)

    output = stream.getvalue()
    assert '"event":"capture_write_error"' in output
    assert '"event":"capture_cleanup_error"' in output
    assert "sensitive publish detail" not in output
    assert "sensitive cleanup detail" not in output
    assert str(tmp_path) not in output
    # The failed unlink leaves only the temporary this invocation created.
    leftovers = list(tmp_path.iterdir())
    assert len(leftovers) == 1
    assert leftovers[0].name.startswith(".capture-")


def test_unlink_failure_after_publish_is_cleanup_error_not_write_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    original_unlink = google_flights.os.unlink

    def failing_unlink(path, *args, **kwargs):
        if str(path).endswith(".tmp"):
            raise OSError("sensitive cleanup detail")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(google_flights.os, "unlink", failing_unlink)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    try:
        _capture()
    finally:
        logger.removeHandler(handler)

    final_file = tmp_path / "google-flights-42-outbound.json"
    assert final_file.read_text() == '{"payload":[1,2,3]}'
    assert len(list(tmp_path.glob(".capture-*.tmp"))) == 1
    output = stream.getvalue()
    assert '"event":"capture_saved"' in output
    assert '"event":"capture_cleanup_error"' in output
    assert '"event":"capture_write_error"' not in output
    assert str(tmp_path) not in output
    assert "sensitive cleanup detail" not in output


def test_existing_capture_unlink_failure_is_cleanup_error_not_write_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    final_file = tmp_path / "google-flights-42-outbound.json"
    final_file.write_text("preexisting content")
    original_unlink = google_flights.os.unlink

    def failing_unlink(path, *args, **kwargs):
        if str(path).endswith(".tmp"):
            raise OSError("sensitive cleanup detail")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(google_flights.os, "unlink", failing_unlink)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    try:
        _capture()
    finally:
        logger.removeHandler(handler)

    assert final_file.read_text() == "preexisting content"
    assert len(list(tmp_path.glob(".capture-*.tmp"))) == 1
    output = stream.getvalue()
    assert '"event":"capture_already_exists"' in output
    assert '"event":"capture_cleanup_error"' in output
    assert '"event":"capture_write_error"' not in output


def test_existing_directory_with_wrong_owner_is_rejected(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(directory))
    original_fstat = google_flights.os.fstat

    def fstat_with_foreign_owner(fd):
        original_info = original_fstat(fd)
        info = Mock(wraps=original_info)
        info.st_mode = original_info.st_mode
        info.st_uid = original_info.st_uid + 1
        return info

    monkeypatch.setattr(google_flights.os, "fstat", fstat_with_foreign_owner)
    _capture()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert list(directory.iterdir()) == []


def test_capture_file_has_private_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path / "private"))
    _capture()
    directory, = [p for p in tmp_path.iterdir()]
    file, = list(directory.iterdir())
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_capture_rejects_content_over_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture('<script class="ds:1">' + ("x" * (google_flights.CAPTURE_MAX_BYTES + 1)) + "</script>")
    assert list(tmp_path.iterdir()) == []


def test_missing_script_does_not_save_html(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    _capture("<html>page secret</html>")
    assert list(tmp_path.iterdir()) == []


def test_write_errors_are_diagnostic_and_nonfatal(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(google_flights.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError(SECRET)))
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    _capture()
    logger.removeHandler(handler)
    assert '"event":"capture_write_error"' in stream.getvalue()
    assert SECRET not in stream.getvalue()


def test_capture_logs_never_contain_response_content(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    _capture(HTML.replace('{"payload":[1,2,3]}', SECRET))
    logger.removeHandler(handler)
    assert SECRET not in stream.getvalue()


def test_parse_call_and_exception_behavior_are_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    failure = TypeError("original parser failure")
    monkeypatch.setattr(google_flights, "_fetch_html", lambda _query: HTML)
    parser = pytest.MonkeyPatch()
    parser.setattr(google_flights, "parse", lambda _html: (_ for _ in ()).throw(failure))
    try:
        with diagnostic_context(operation="scheduled_search", search_id=42, leg="outbound"):
            with pytest.raises(google_flights.ScraperError) as caught:
                google_flights.search_leg("PSA", "CAG", datetime(2027, 1, 1))
        assert caught.value.__cause__ is failure
    finally:
        parser.undo()


def test_capture_error_does_not_prevent_search_leg_parsing(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(google_flights, "_fetch_html", lambda _query: HTML)
    original_link = google_flights.os.link

    def failing_capture_link(source, destination, *args, **kwargs):
        if destination.endswith("-outbound.json"):
            raise OSError("capture failed")
        return original_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(google_flights.os, "link", failing_capture_link)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(diagnostics._JsonFormatter())
    logger = diagnostics.get_logger()
    logger.addHandler(handler)
    flight = Mock()
    flight.price = "50.00"
    flight.airlines = ["Airline"]
    segment = Mock()
    segment.departure.time = (9, 30)
    flight.flights = [segment]
    monkeypatch.setattr(google_flights, "parse", lambda _html: [flight])
    try:
        with diagnostic_context(operation="scheduled_search", search_id=42, leg="outbound"):
            result = google_flights.search_leg("PSA", "CAG", datetime(2027, 1, 1))
    finally:
        logger.removeHandler(handler)
    assert len(result) == 1
    assert result[0].price_eur == 50.0
    assert result[0].airlines == ["Airline"]
    assert '"event":"capture_write_error"' in stream.getvalue()
    assert not (tmp_path / "google-flights-42-outbound.json").exists()


def test_diagnostic_context_reaches_scraper_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_SEARCH_ID", "42")
    monkeypatch.setenv("FLIGHTBOT_CAPTURE_DIR", str(tmp_path))
    with diagnostic_context(operation="scheduled_search", search_id=42, leg="outbound"):
        context = context_snapshot()
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(context.run, google_flights._capture_search_script, HTML).result(timeout=5)
    file, = list(tmp_path.iterdir())
    assert file.read_text() == '{"payload":[1,2,3]}'
