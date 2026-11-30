"""Regime calendar definitions, label payloads and hashes (design.md sections 1, 3 and 4).

A definition holds **parameters only**. Nothing derived from data lives here: the frozen
ground-truth volatility median is a version's ``frozen_stats``, so the default definition
is a constant and its hash can be pinned. A changed parameter changes the hash, and a new
hash is a new calendar version.
"""

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

LabelSet = Literal["ground_truth", "detector"]
LABEL_SETS: tuple[str, ...] = ("ground_truth", "detector")

Direction = Literal["up", "down"]
VolatilityLevel = Literal["high", "low"]

#: Wave scales in the order they are reported; the label key is ``leg_<scale>``.
SCALES: tuple[str, ...] = ("minor", "intermediate", "major")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WaveScales(_Strict):
    """ATR multiples that confirm a turning point at each scale."""

    minor: float = Field(default=3.0, gt=0)
    intermediate: float = Field(default=6.0, gt=0)
    major: float = Field(default=12.0, gt=0)


class GroundTruthDefinition(_Strict):
    """Hindsight labels: wave legs per scale, ranging flag, volatility level."""

    label_set: Literal["ground_truth"] = "ground_truth"
    atr_window: int = Field(default=20, ge=2)
    scales: WaveScales = Field(default_factory=WaveScales)
    efficiency_window: int = Field(default=21, ge=3)
    #: ER below this is ``ranging``. 0.2 since SPY v2 (Allay, 2026-11-27); SPY ground-truth
    #: v1 was built at 0.3 and is reached with ``{"ranging_threshold": 0.3}``.
    ranging_threshold: float = Field(default=0.2, gt=0, lt=1)
    volatility_window: int = Field(default=21, ge=3)
    annualisation: int = Field(default=252, ge=1)

    @field_validator("efficiency_window", "volatility_window")
    @classmethod
    def _odd(cls, value: int) -> int:
        if value % 2 == 0:
            raise ValueError("a centred window needs an odd number of sessions")
        return value


class SmaRule(_Strict):
    """``up`` when the close is above the simple moving average of closes up to *t*."""

    window: int = Field(default=200, ge=2)


class ChannelRule(_Strict):
    """``up`` when the close is at or above the midpoint of the trailing high-low range."""

    window: int = Field(default=100, ge=2)


class SwingRule(_Strict):
    """Swing highs and lows confirmed ``bars`` sessions later; higher highs with higher
    lows are ``up``, lower both ``down``, mixed keeps the previous state (Q10)."""

    bars: int = Field(default=5, ge=1)


class VolatilityRule(_Strict):
    """``high`` when the trailing ``window``-return realised volatility is above its own
    median over the trailing ``lookback`` sessions (never the full sample)."""

    window: int = Field(default=20, ge=2)
    lookback: int = Field(default=252, ge=2)
    annualisation: int = Field(default=252, ge=1)


#: Detector keys in panel order; the first four are trend detectors.
TREND_DETECTORS: tuple[str, ...] = ("sma200", "sma50", "channel100", "swing5")
#: The volatility key, shared by the detector panel and the ground truth.
VOLATILITY = "volatility"
DETECTOR_KEYS: tuple[str, ...] = (*TREND_DETECTORS, VOLATILITY)


class DetectorDefinition(_Strict):
    """Past-data-only labels. Version 1 had ``sma200`` only; version 2 (phase 3) is the
    five-detector panel. A rule set to ``None`` is left out of the definition, its hash and
    the label payload, so ``{"sma50": None, ...}`` reaches version 1's exact hash."""

    label_set: Literal["detector"] = "detector"
    warmup_sessions: int = Field(default=272, ge=0)
    sma200: SmaRule = Field(default_factory=SmaRule)
    sma50: SmaRule | None = Field(default_factory=lambda: SmaRule(window=50))
    channel100: ChannelRule | None = Field(default_factory=ChannelRule)
    swing5: SwingRule | None = Field(default_factory=SwingRule)
    volatility: VolatilityRule | None = Field(default_factory=VolatilityRule)


Definition = GroundTruthDefinition | DetectorDefinition


class GroundTruthLabels(_Strict):
    """One session's ground-truth payload. ``None`` means not final (yet) or undefined."""

    leg_minor: Direction | None
    leg_intermediate: Direction | None
    leg_major: Direction | None
    ranging: bool | None
    volatility: VolatilityLevel | None


class DetectorLabels(_Strict):
    """One session's detector payload. Version 1 rows carry ``sma200`` only; the phase 3
    keys are validated when present and never added to a row that lacks them."""

    sma200: Direction | None
    sma50: Direction | None = None
    channel100: Direction | None = None
    swing5: Direction | None = None
    volatility: VolatilityLevel | None = None


PAYLOADS: dict[str, type[_Strict]] = {
    "ground_truth": GroundTruthLabels,
    "detector": DetectorLabels,
}
DEFINITIONS: dict[str, type[_Strict]] = {
    "ground_truth": GroundTruthDefinition,
    "detector": DetectorDefinition,
}


def default_definition(label_set: str) -> Definition:
    """The default definition of a label set."""
    return DEFINITIONS[label_set]()  # type: ignore[return-value]


def _merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def build_definition(label_set: str, overrides: dict[str, Any] | None = None) -> Definition:
    """The default definition with ``overrides`` deep-merged in. Unknown keys raise."""
    base = default_definition(label_set).model_dump(mode="json")
    merged = _merge(base, overrides or {})
    return DEFINITIONS[label_set].model_validate(merged)  # type: ignore[return-value]


def definition_json(definition: Definition) -> dict[str, Any]:
    """The definition as stored and hashed: a switched-off (``None``) rule is left out."""
    return definition.model_dump(mode="json", exclude_none=True)


def canonical_json(definition: Definition) -> str:
    """Sorted-key, whitespace-free JSON of a definition: the text that is hashed."""
    return json.dumps(definition_json(definition), sort_keys=True, separators=(",", ":"))


def detector_keys(stored: dict[str, Any]) -> tuple[str, ...]:
    """The detectors a stored (or dumped) detector definition labels, in panel order.

    Read from the stored JSON itself, never through the model, whose defaults would add
    the phase 3 detectors to a version 1 definition.
    """
    return tuple(key for key in DETECTOR_KEYS if stored.get(key) is not None)


def definition_hash(definition: Definition) -> str:
    """sha256 of the canonical definition JSON."""
    return hashlib.sha256(canonical_json(definition).encode()).hexdigest()


def bar_hash(open_: float, high: float, low: float, close: float) -> str:
    """Truncated sha256 of one session's OHLC, as read. Stable for the same prices."""
    text = "|".join(repr(float(v)) for v in (open_, high, low, close))
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def validate_labels(
    label_set: str, labels: dict[str, Any], definition: Definition | None = None
) -> dict[str, Any]:
    """The payload checked against its label set's model; raises ``ValidationError``.

    Only the keys given are returned. With a detector ``definition``, the payload must
    carry exactly that definition's detectors (``ValueError`` otherwise).
    """
    if isinstance(definition, DetectorDefinition):
        expected = detector_keys(definition_json(definition))
        if tuple(k for k in DETECTOR_KEYS if k in labels) != expected or set(labels) - set(
            DETECTOR_KEYS
        ):
            raise ValueError(f"detector payload keys {sorted(labels)} != {list(expected)}")
    model = PAYLOADS[label_set].model_validate(labels)
    return model.model_dump(mode="json", include=set(labels))
