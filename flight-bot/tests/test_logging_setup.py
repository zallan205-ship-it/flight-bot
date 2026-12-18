"""Il token Telegram non deve mai finire nei log, in nessuna forma."""
import io
import logging

import logging_setup
from logging_setup import SecretRedactionFilter, configure_logging, redact_secrets

FAKE_TOKEN = "123456789:AAEfake-token-for-tests-only_1234567890"
FAKE_URL = f"https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates"


def _capture(logger_name="flight_bot.test"):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactionFilter())
    logger = logging.getLogger(logger_name)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_redact_telegram_url():
    assert FAKE_TOKEN not in redact_secrets(f"POST {FAKE_URL} 200")
    assert "api.telegram.org/bot[REDACTED]/getUpdates" in redact_secrets(FAKE_URL)


def test_redact_bare_token():
    assert FAKE_TOKEN not in redact_secrets(f"token={FAKE_TOKEN}")


def test_redact_token_surrounded_by_underscores():
    assert FAKE_TOKEN not in redact_secrets(f"_{FAKE_TOKEN}_")


def test_normal_message_unchanged():
    message = "Ricerca PSA->CAG completata: 42 EUR, 3 risultati"
    assert redact_secrets(message) == message


def test_token_redacted_in_message_and_args():
    logger, stream = _capture()
    logger.info("HTTP Request: POST %s", FAKE_URL)
    logger.info(f"url diretta {FAKE_URL}")
    output = stream.getvalue()
    assert FAKE_TOKEN not in output
    assert output.count("[REDACTED]") == 2


def test_token_redacted_in_exception():
    logger, stream = _capture()
    try:
        raise RuntimeError(f"richiesta fallita verso {FAKE_URL}")
    except RuntimeError:
        logger.exception("errore Telegram")
    output = stream.getvalue()
    assert FAKE_TOKEN not in output
    assert "RuntimeError" in output


def test_token_redacted_in_custom_exception_str():
    class LeakyError(Exception):
        def __str__(self):
            return f"fallito verso {FAKE_URL}"

    logger, stream = _capture()
    try:
        raise LeakyError()
    except LeakyError:
        logger.exception("errore Telegram")
    assert FAKE_TOKEN not in stream.getvalue()


def test_configure_logging_limits_http_loggers():
    root = logging.getLogger()
    saved = [(handler, list(handler.filters)) for handler in root.handlers]
    saved_levels = {
        name: logging.getLogger(name).level for name in ("httpx", "httpcore")
    }
    try:
        configure_logging()
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
        root_handlers = root.handlers
        assert root_handlers
        assert all(
            any(isinstance(f, SecretRedactionFilter) for f in handler.filters)
            for handler in root_handlers
        )
    finally:
        for handler, filters in saved:
            handler.filters = filters
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
