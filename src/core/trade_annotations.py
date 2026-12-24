"""Per-trade strategy metadata: the optional port, a validating recorder and normalisation.

A strategy may attach a small JSON object to each position it opens (setup type, filter flags,
scores) so one stored trade set can be grouped afterwards instead of re-running a backtest per
filter. It records the object under ``str(client_order_id)`` of the position's *opening* order.
Strategies that do not implement :class:`TradeAnnotationSource` are unaffected.

Every value is normalised before it is stored (``normalize_metadata``): ``Decimal`` becomes an
exact canonical string, numbers must survive a round trip through PostgreSQL ``JSONB``, text
must be storable, and the size, depth and cycle limits are enforced *during* the traversal.
The module imports nothing from Nautilus, so it is unit-testable and safe in any process.
"""

from __future__ import annotations

import copy
import inspect
import json
import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, NoReturn, Protocol, runtime_checkable

MAX_ANNOTATION_BYTES = 16 * 1024
MAX_DEPTH = 32
MAX_DECIMAL_CHARS = 64
INT_MIN, INT_MAX = -(2**63), 2**63 - 1
FLOAT_LIMIT = 1e15  # JSONB keeps numbers as numeric: larger floats would not read back equal
_MAX_SEGMENT_CHARS = 64
_MAX_PATH_CHARS = 200

Path = tuple[str | int, ...]


_MAX_MESSAGE_CHARS = 1000
_MISSING = object()


def _storage_safe(message: str) -> str:
    """Plain ASCII without NUL, shortened: PostgreSQL ``text`` rejects NUL and bad Unicode.

    Text that is already escaped (an ``ascii()``-style key path) is left as it is.
    """
    safe = message.replace("\x00", "\\x00").encode("ascii", "backslashreplace").decode("ascii")
    return safe if len(safe) <= _MAX_MESSAGE_CHARS else safe[:_MAX_MESSAGE_CHARS] + "..."


class AnnotationError(ValueError):
    """An annotation cannot be stored.

    The message is plain ASCII, free of NUL and short, and names the key path: it is stored in
    ``backtest_runs.error_message``, so it is made storage-safe here, whoever raises it (a
    strategy's own ``AnnotationError`` included).
    """

    def __init__(self, message: object = "") -> None:
        super().__init__(_storage_safe(str(message)))


@runtime_checkable
class TradeAnnotationSource(Protocol):
    """Optional strategy port: metadata by the client order id that opened each position."""

    def trade_annotations(self) -> Mapping[str, Mapping[str, Any]]:
        """``str(client_order_id)`` of an opening order -> its metadata object."""
        ...


def _escape(text: str) -> str:
    """``ascii()``-style escaping without the quotes, shortened: always safe to store.

    Only a bounded prefix is escaped, so an enormous key never costs memory just to name it.
    """
    escaped = ascii(text[: _MAX_SEGMENT_CHARS + 1])[1:-1]
    if len(text) > _MAX_SEGMENT_CHARS or len(escaped) > _MAX_SEGMENT_CHARS:
        escaped = escaped[:_MAX_SEGMENT_CHARS] + "..."
    return escaped


def render_path(path: Path) -> str:
    """``flags.momentum`` / ``tags[1]``: the location of a value, ASCII only."""
    out = ""
    for segment in path:
        if isinstance(segment, int):
            out += f"[{segment}]"
        else:
            out += ("." if out else "") + _escape(segment)
    out = out or "<annotation>"
    return out if len(out) <= _MAX_PATH_CHARS else out[:_MAX_PATH_CHARS] + "..."


def _fail(path: Path, reason: str) -> NoReturn:
    raise AnnotationError(f"{render_path(path)}: {reason}")


class _Budget:
    """Running size of the compact JSON text, checked as each token is emitted."""

    def __init__(self) -> None:
        self.used = 0

    def spend(self, size: int, path: Path) -> None:
        self.used += size
        if self.used > MAX_ANNOTATION_BYTES:
            _fail(path, f"annotation exceeds 16 KiB of compact JSON ({MAX_ANNOTATION_BYTES} bytes)")


def _text(value: str, path: Path, budget: _Budget, *, what: str) -> str:
    """A storable string: no NUL, no lone surrogate, and its JSON size counted."""
    if len(value) > MAX_ANNOTATION_BYTES:  # cannot fit; do not encode a huge string
        budget.spend(len(value), path)
    if "\x00" in value:
        _fail(path, f"{what} contains a NUL character, which PostgreSQL JSONB cannot store")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(path, f"{what} contains a lone surrogate (invalid Unicode)")
    budget.spend(len(json.dumps(value, ensure_ascii=False).encode("utf-8")), path)
    return value if type(value) is str else str.__str__(value)


def decimal_text(value: Decimal, path: Path) -> str:
    """The exact plain string for a ``Decimal``, from its digits and exponent only.

    Nothing here depends on the active ``decimal`` context (no ``normalize``/``quantize``).
    """
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        _fail(path, "NaN and infinite decimals are not allowed")
    text = "".join(map(str, digits)).lstrip("0")
    if not text:
        return "0"
    stripped = text.rstrip("0")
    exponent += len(text) - len(stripped)
    text = stripped
    point = len(text) + exponent  # digits left of the decimal point
    if exponent >= 0:
        size = point
    elif point > 0:
        size = len(text) + 1
    else:
        size = 2 - point + len(text)
    if size + bool(sign) > MAX_DECIMAL_CHARS:  # checked before anything is expanded
        _fail(path, f"decimal needs more than {MAX_DECIMAL_CHARS} characters in plain form")
    if exponent >= 0:
        plain = text + "0" * exponent
    elif point > 0:
        plain = f"{text[:point]}.{text[point:]}"
    else:
        plain = f"0.{'0' * -point}{text}"
    return ("-" if sign else "") + plain


def _number(value: int | float | Decimal, path: Path, budget: _Budget) -> Any:
    if isinstance(value, Decimal):
        text = decimal_text(value, path)
        return _text(text, path, budget, what="decimal")
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(path, "NaN and infinite numbers are not allowed")
        if abs(value) >= FLOAT_LIMIT:
            _fail(path, "float magnitude of 1e15 or more is not allowed (use a Decimal)")
        budget.spend(len(repr(float(value))), path)
        return float(value)
    if not INT_MIN <= value <= INT_MAX:
        _fail(path, "integer outside the signed 64-bit range (use a Decimal)")
    budget.spend(len(str(int(value))), path)
    return int(value)


def _moment(value: datetime, path: Path, budget: _Budget) -> str:
    """ISO 8601 as written: an aware value keeps its own offset, a naive one gets none."""
    if value != value:  # pandas NaT is a datetime subclass that compares unequal to itself
        _fail(path, "NaT is not a valid timestamp")
    try:
        text = value.isoformat()
    except Exception as exc:  # a tzinfo that raises must not escape as a bare crash
        _fail(path, f"datetime cannot be written ({type(exc).__name__})")
    return _text(text, path, budget, what="datetime")


def _walk(value: Any, path: Path, depth: int, budget: _Budget, active: set[int]) -> Any:
    if value is None:
        budget.spend(4, path)
        return None
    if isinstance(value, bool):
        budget.spend(4 if value else 5, path)
        return bool(value)
    if isinstance(value, str):
        return _text(value, path, budget, what="string")
    if isinstance(value, (int, float, Decimal)):
        return _number(value, path, budget)
    if isinstance(value, datetime):
        return _moment(value, path, budget)
    if isinstance(value, (Mapping, list, tuple)):
        return _container(value, path, depth, budget, active)
    _fail(path, f"unsupported type {type(value).__name__}")


def _container(value: Any, path: Path, depth: int, budget: _Budget, active: set[int]) -> Any:
    if depth > MAX_DEPTH:
        _fail(path, f"nesting deeper than {MAX_DEPTH} levels")
    if id(value) in active:
        _fail(path, "cycle: the value contains itself")
    active.add(id(value))
    try:
        budget.spend(2, path)  # the braces or brackets
        if isinstance(value, Mapping):
            return _mapping(value, path, depth, budget, active)
        out = []
        for index, item in enumerate(value):
            if index:
                budget.spend(1, path)
            out.append(_walk(item, (*path, index), depth + 1, budget, active))
        return out
    finally:
        active.discard(id(value))


def _mapping(value: Mapping, path: Path, depth: int, budget: _Budget, active: set[int]) -> dict:
    out: dict[str, Any] = {}
    for position, (key, item) in enumerate(value.items()):
        if not isinstance(key, str):
            _fail(path, f"key must be a str, got {type(key).__name__}")
        key = _text(key, (*path, key), budget, what="key")
        budget.spend(1 + (1 if position else 0), (*path, key))  # the colon and the comma
        out[key] = _walk(item, (*path, key), depth + 1, budget, active)
    return out


def normalize_metadata(value: Mapping[str, Any], *, path: Path = ()) -> dict[str, Any]:
    """The JSON-storable form of an annotation, or ``AnnotationError`` naming the key path."""
    if not isinstance(value, Mapping):
        _fail(path, f"annotation must be a mapping, got {type(value).__name__}")
    try:
        result = _walk(value, path, 1, _Budget(), set())
    except AnnotationError:
        raise
    except Exception as exc:  # a lazy mapping or a odd subclass that raises while it is read
        raise AnnotationError(
            f"{render_path(path)}: value could not be read ({type(exc).__name__}: {exc})"
        ) from exc
    assert isinstance(result, dict)
    return result


def validate_order_id(order_id: object) -> str:
    """An opening-order-id key: a non-empty ``str`` that PostgreSQL can store."""
    if not isinstance(order_id, str):
        raise AnnotationError(
            "opening order id must be a str (use str(client_order_id)), "
            f"got {type(order_id).__name__}"
        )
    if not order_id:
        raise AnnotationError("opening order id must not be empty")
    if "\x00" in order_id:
        raise AnnotationError(f"opening order id {_escape(order_id)!r} contains a NUL character")
    try:
        order_id.encode("utf-8")
    except UnicodeEncodeError:
        raise AnnotationError(
            f"opening order id {_escape(order_id)!r} contains a lone surrogate"
        ) from None
    return order_id if type(order_id) is str else str.__str__(order_id)


class TradeAnnotations:
    """Per-strategy store that validates each annotation when it is recorded."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    def record(self, opening_order_id: str, metadata: Mapping[str, Any]) -> None:
        """Store ``metadata`` for the order that opens a position; refuses an id seen before."""
        order_id = validate_order_id(opening_order_id)
        if order_id in self._items:
            raise AnnotationError(f"opening order id {_escape(order_id)!r} is already annotated")
        self._items[order_id] = normalize_metadata(metadata)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """A copy of everything recorded: what ``trade_annotations()`` should return."""
        return copy.deepcopy(self._items)


def _snapshot_of(strategy: object) -> list[tuple[Any, Any]]:
    """What a strategy's port returns as ``(order id, metadata)`` pairs, or an
    ``AnnotationError`` saying how it is wrong.

    Presence is decided statically, so a property that raises ``AttributeError`` is a broken
    port, not a missing one; every failure while resolving, calling or reading the snapshot is
    reported as an ``AnnotationError`` (storage-safe) so it fails the run.
    """
    label = type(strategy).__name__
    if inspect.getattr_static(strategy, "trade_annotations", _MISSING) is _MISSING:
        return []  # the strategy does not implement the optional port
    try:
        port = getattr(strategy, "trade_annotations")
        if not callable(port):
            raise AnnotationError(f"{label}.trade_annotations must be a method returning a mapping")
        snapshot = port()
        if snapshot is None:
            return []
        if not isinstance(snapshot, Mapping):
            raise AnnotationError(
                f"{label}.trade_annotations() must return a mapping, got {type(snapshot).__name__}"
            )
        return list(snapshot.items())
    except AnnotationError:
        raise
    except Exception as exc:
        raise AnnotationError(
            f"{label}.trade_annotations() raised {type(exc).__name__}: {exc}"
        ) from exc


def collect_annotations(strategies: Iterable[object]) -> dict[str, dict[str, Any]]:
    """Every strategy's annotations, validated again (the port does not trust the recorder).

    Strategies without the port contribute nothing. A bad value, a bad order-id key or one
    opening order id given by two strategies raises ``AnnotationError`` naming the key path or
    the order id, so a caller can fail the run before any trade is persisted.
    """
    merged: dict[str, dict[str, Any]] = {}
    for strategy in strategies:
        for key, metadata in _snapshot_of(strategy):
            order_id = validate_order_id(key)
            if order_id in merged:
                raise AnnotationError(
                    f"opening order id {_escape(order_id)!r} is annotated by more than one strategy"
                )
            try:
                merged[order_id] = normalize_metadata(metadata)
            except AnnotationError as exc:
                raise AnnotationError(f"order {_escape(order_id)!r}: {exc}") from exc
    return merged
