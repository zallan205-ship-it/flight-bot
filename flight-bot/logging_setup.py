"""Configurazione logging con protezione dei segreti.

Il token Telegram viaggia negli URL delle richieste API: se un logger HTTP
registra quegli URL, il token finisce in chiaro nei log. Qui lo impediamo
in due modi indipendenti:

1. i logger ``httpx``/``httpcore`` sono limitati a WARNING, così le normali
   richieste non vengono registrate;
2. un filtro di redazione oscura qualsiasi token Telegram presente nei
   messaggi, negli argomenti di formattazione e nelle eccezioni, prima che
   il record raggiunga gli handler.
"""
import logging
import re
import traceback

_TELEGRAM_URL_RE = re.compile(r"(api\.telegram\.org/bot)[^/\s'\"]+")
_TELEGRAM_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{20,}")
REDACTED = "[REDACTED]"


def redact_secrets(text: str) -> str:
    """Oscura token Telegram in URL e in forma libera."""
    text = _TELEGRAM_URL_RE.sub(r"\1" + REDACTED, text)
    return _TELEGRAM_TOKEN_RE.sub(REDACTED, text)


def _redact_value(value):
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    return value


class SecretRedactionFilter(logging.Filter):
    """Redige i segreti dal record prima dell'emissione.

    La redazione avviene in place ed è idempotente: se più handler
    consumano lo stesso record, tutti vedono la versione già oscurata.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            record.args = _redact_value(record.args)
        if record.exc_info and record.exc_info[1] is not None:
            # Redige gli argomenti dell'eccezione (e delle cause collegate)
            # così anche il traceback formattato dopo resta pulito, senza
            # distruggere exc_info per gli altri handler.
            seen = set()
            exc = record.exc_info[1]
            while exc is not None and id(exc) not in seen:
                seen.add(id(exc))
                exc.args = _redact_value(exc.args)
                exc = exc.__cause__ or exc.__context__
            # Anche un __str__ personalizzato dell'eccezione potrebbe
            # contenere il token fuori da args: il traceback formattato
            # viene redatto e riusato dal formatter.
            record.exc_text = redact_secrets(
                "".join(traceback.format_exception(*record.exc_info))
            )
        elif record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)
        return True


def configure_logging() -> None:
    """Logging applicativo a INFO, logger HTTP a WARNING, redazione attiva."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    redaction = SecretRedactionFilter()
    handlers = list(logging.getLogger().handlers)
    for logger in logging.Logger.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            handlers.extend(logger.handlers)
    for handler in handlers:
        if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
            handler.addFilter(redaction)
