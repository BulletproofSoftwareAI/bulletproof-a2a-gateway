"""Render every log record of a logger as exactly one physical line.

Exception text can come from operator code (a custom executor) and repeat text
a caller influenced. ``logger.exception`` appends a traceback whose last line
repeats ``str(exc)`` unescaped, and a custom ``__repr__`` can return anything,
so CR, LF, NEL, U+2028, VT, FF, the FS/GS/RS separators or an ANSI escape in
it would start a forged line in a log pipeline that splits on line breaks
(CodeQL py/log-injection).

``SingleLineLogFilter`` is a logger-level filter: it runs before any handler,
whatever formatter the host process installs, and folds the formatted
traceback into the message with every non-printable character escaped. The
traceback stays in the record, as one line with ``\\n`` between its lines.
"""

from __future__ import annotations

import logging

from .text_safety import class_name, is_interrupt

_NAMED = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
_FORMATTER = logging.Formatter()


def escape_controls(text: str) -> str:
    """Escape CR, LF, tab and every other non-printable character."""
    out = []
    for ch in text:
        if ch in _NAMED:
            out.append(_NAMED[ch])
        elif ch.isprintable():
            out.append(ch)
        else:
            code = ord(ch)
            if code <= 0xFF:
                out.append("\\x%02x" % code)
            elif code <= 0xFFFF:
                out.append("\\u%04x" % code)
            else:
                out.append("\\U%08x" % code)
    return "".join(out)


def _type_name(obj: object) -> str:
    return class_name(obj)  # a plain str; only an interrupt propagates


def _plain_text(value: object) -> str:
    """``str(value)``, or a placeholder naming its type when that fails."""
    try:
        text = str(value)
        return text if type(text) is str else str.__str__(text)
    except BaseException as err:  # noqa: BLE001 - only an interrupt propagates
        if is_interrupt(err):
            raise
        return f"<{_type_name(value)}: str() failed with {_type_name(err)}>"


def _message(record: logging.LogRecord) -> str:
    """``record.getMessage()``, or the template and the error when formatting fails.

    A ``%r`` argument whose ``repr`` raises (any ``BaseException``), or a
    template whose placeholders do not match its arguments, makes ``getMessage``
    raise.
    """
    try:
        return _plain_text(record.getMessage())
    except BaseException as err:  # noqa: BLE001 - only an interrupt propagates
        if is_interrupt(err):
            raise
        return (
            f"log message could not be formatted ({_type_name(err)}); "
            f"template: {_plain_text(record.msg)}"
        )


class SingleLineLogFilter(logging.Filter):
    """Fold message, traceback and stack into one escaped line."""

    marker = "a2a-single-line"

    def filter(self, record: logging.LogRecord) -> bool:
        # This runs inside Logger.handle, which catches nothing: an exception
        # here raises in the code that logged. The standard library formats in
        # Handler.emit and routes errors to handleError, so a log call never
        # raises; this filter keeps that promise by falling back to a safe line,
        # whatever the rendering raised (formatting a traceback reads the
        # exception's __notes__ and its class's __qualname__ and __module__, any
        # of which can raise a BaseException). The one exception: a
        # KeyboardInterrupt, SystemExit or GeneratorExit propagates, never
        # swallowed (decided by type(), see text_safety.is_interrupt).
        try:
            parts = [_message(record)]
            if record.exc_info:
                parts.append(record.exc_text or _FORMATTER.formatException(record.exc_info))
            elif record.exc_text:
                parts.append(record.exc_text)
            if record.stack_info:
                parts.append(record.stack_info)
            text = "\n".join(parts)
        except BaseException as err:  # noqa: BLE001 - a log call must never raise
            if is_interrupt(err):
                raise
            text = f"log record could not be rendered ({_type_name(err)})"
        record.msg = escape_controls(text)
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


def install(logger: logging.Logger) -> None:
    """Add the filter once (the test suite re-imports modules that call this)."""
    if not any(getattr(f, "marker", None) == SingleLineLogFilter.marker for f in logger.filters):
        logger.addFilter(SingleLineLogFilter())


def get_logger(name: str) -> logging.Logger:
    """``logging.getLogger(name)`` with the single-line filter installed.

    Every module in ``src/`` takes its logger from here. A logger-level filter
    applies only to records logged on that logger, not to records a child
    logger propagates up, so a filter on a common parent such as ``src`` would
    cover nothing: each logger needs its own.
    """
    logger = logging.getLogger(name)
    install(logger)
    return logger
