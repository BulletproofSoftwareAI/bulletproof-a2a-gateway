"""Text that has to reach a client as UTF-8.

A Python ``str`` can hold a lone surrogate (``"\\ud800"``): an executor can return
one, and the JSON escape ``"\\ud800"`` in a request body decodes to one. Such a
string passes an ``isinstance(value, str)`` check but cannot be encoded as UTF-8,
so the JSON response that carries it fails with a 500 after the work is done.
"""

from __future__ import annotations

import math
import traceback
from typing import Any


def encodes_as_utf8(text: str) -> bool:
    """True when ``text`` encodes as UTF-8 (it holds no lone surrogate)."""
    try:
        # str.encode, not text.encode: a str subclass may override encode().
        str.encode(text, "utf-8")
    except UnicodeEncodeError:
        return False
    return True


def holds_unencodable_text(value: Any) -> bool:
    """True when any string in a decoded JSON value (keys included) is not UTF-8.

    Iterative, so a deeply nested body cannot exhaust the stack.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if not encodes_as_utf8(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


#: What :func:`class_name` returns when a class name cannot be read as text.
FALLBACK_CLASS_NAME = "exception"

#: Raised while naming or describing an exception, these are never swallowed
#: (src/audit.py PROPAGATE holds the same three): they are handed back to the
#: caller when it passes an ``interrupts`` list, and re-raised when it does not.
_INTERRUPTS = (KeyboardInterrupt, SystemExit, GeneratorExit)


def is_interrupt(err: BaseException) -> bool:
    """True when ``err`` is a ``KeyboardInterrupt``, ``SystemExit`` or ``GeneratorExit``.

    Decided by ``type(err)``, which does not consult ``err.__class__``:
    ``isinstance`` reads that attribute, and an executor's exception can make it
    raise (``isinstance`` then raises) or name a class the object is not.
    ``issubclass`` on the real type never raises.
    """
    return issubclass(type(err), _INTERRUPTS)


def _keep_interrupt(err: BaseException, interrupts: list[BaseException] | None) -> None:
    """Hand an interrupt back through ``interrupts``; without a list, re-raise it."""
    if is_interrupt(err):
        if interrupts is None:
            raise err
        interrupts.append(err)


def class_name(obj: object, interrupts: list[BaseException] | None = None) -> str:
    """``type(obj).__name__`` as a plain, UTF-8 encodable str.

    A metaclass can make ``__name__`` raise, or return an object (or a str
    subclass) whose formatting raises. Either is replaced by
    :data:`FALLBACK_CLASS_NAME`; a lone surrogate in the name becomes U+FFFD.
    A ``KeyboardInterrupt``, ``SystemExit`` or ``GeneratorExit`` raised by the
    lookup is appended to ``interrupts`` when a list is given (the caller ends
    its work, then re-raises it); with no list it propagates. Nothing else is
    ever raised.
    """
    try:
        name = type(obj).__name__
    except BaseException as err:  # noqa: BLE001 - only an interrupt leaves this helper
        _keep_interrupt(err, interrupts)
        return FALLBACK_CLASS_NAME
    if type(name) is not str:
        return FALLBACK_CLASS_NAME
    return replace_unencodable(name)


def describe_exception(exc: BaseException, interrupts: list[BaseException] | None = None) -> str:
    """``str(exc)`` as plain, UTF-8 encodable text.

    An executor's exception class is operator code: its ``__str__`` can raise
    (any ``BaseException``) or return a non-str (``str()`` then raises
    ``TypeError``), its class name can be unreadable, and its text can hold a
    lone surrogate. Each of these, raised inside an ``except`` block, left the
    job unfinished. A text that cannot be produced is replaced by one naming the
    class (:func:`class_name`). Interrupts are treated as in :func:`class_name`:
    with an ``interrupts`` list this never raises.
    """
    try:
        text = str(exc)
        if type(text) is not str:
            text = str.__str__(text)  # a str subclass: take the plain characters
    except BaseException as err:  # noqa: BLE001 - only an interrupt leaves this helper
        _keep_interrupt(err, interrupts)
        text = f"<{class_name(exc, interrupts)}: str() failed with {class_name(err, interrupts)}>"
    return replace_unencodable(text)


def describe_repr(obj: object, interrupts: list[BaseException] | None = None) -> str:
    """``repr(obj)`` as plain, UTF-8 encodable text; as :func:`describe_exception`.

    A ``__repr__`` is operator code too: it can raise any ``BaseException``.
    """
    try:
        text = repr(obj)
        if type(text) is not str:
            text = str.__str__(text)
    except BaseException as err:  # noqa: BLE001 - only an interrupt leaves this helper
        _keep_interrupt(err, interrupts)
        text = f"<{class_name(obj, interrupts)}: repr() failed with {class_name(err, interrupts)}>"
    return replace_unencodable(text)


def describe_traceback(exc: BaseException, interrupts: list[BaseException] | None = None) -> str:
    """The formatted traceback of ``exc`` (what ``logger.exception`` appends), as text.

    Formatting a traceback reads more operator code than ``str(exc)``: the
    exception's ``__notes__``, its class's ``__qualname__`` and ``__module__``
    (which a metaclass can make raise), and the same for every chained cause.
    The standard library catches only ``Exception`` there. A traceback that
    cannot be formatted is replaced by one line naming the class and the error.
    Interrupts are treated as in :func:`class_name`.
    """
    try:
        text = "".join(traceback.format_exception(exc))
        if type(text) is not str:
            text = str.__str__(text)
    except BaseException as err:  # noqa: BLE001 - only an interrupt leaves this helper
        _keep_interrupt(err, interrupts)
        text = (
            f"<traceback of {class_name(exc, interrupts)} could not be formatted:"
            f" {class_name(err, interrupts)}>"
        )
    return replace_unencodable(text.rstrip("\n"))


def replace_unencodable(value: Any) -> Any:
    """Copy ``value`` with each lone surrogate replaced by U+FFFD and each
    non-finite number (which JSON cannot carry) by its text, such as ``"nan"``.

    For small, gateway-built structures (validation error details). A valid
    surrogate pair is kept as the character it encodes.
    """
    if isinstance(value, str):
        if encodes_as_utf8(value):
            return value
        return str.encode(value, "utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, float) and not math.isfinite(value):
        return float.__repr__(value)
    if isinstance(value, dict):
        return {replace_unencodable(k): replace_unencodable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [replace_unencodable(v) for v in value]
    return value
