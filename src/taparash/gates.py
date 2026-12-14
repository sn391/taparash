"""Custom gate plugins for the Taparash pipeline.

A *gate* inspects one chunk and either lets it through or rejects it with a
reason code.  Custom gates run on the coordinator after the built-in stateless
gates and, depending on ``stage``, either before the deduplication gates
(``"pre_dedup"``, the default) or after them (``"post_dedup"``).

Writing a gate::

    from taparash import TaparashFilter
    from taparash.gates import Gate, GateOutcome

    class NoInternalCodenames(Gate):
        name = "no_codenames"
        reason_code = "INTERNAL_CODENAME"

        def check(self, text, context):
            if "project-x" in text.lower():
                return GateOutcome(False, detail="Mentions an internal codename")
            return True

    f = TaparashFilter()
    f.register_gate(NoInternalCodenames())

Plain functions work too::

    f.register_gate(FunctionGate("min_words", lambda text, ctx: len(text.split()) >= 5,
                                 reason_code="TOO_FEW_WORDS"))

Gates can also be shipped as packages through the ``taparash.gates`` entry
point group, or referenced as ``"package.module:attribute"`` strings (see
:func:`load_gate`).  A gate that raises is treated as a rejection
(``GATE_ERROR``) so a broken plugin can never silently let data through.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union, cast

STAGES = ("pre_dedup", "post_dedup")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_\-]{0,63}$")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")

RESERVED_REASON_CODES = frozenset(
    {
        "LENGTH_TOO_SHORT",
        "LENGTH_TOO_LONG",
        "HIGH_ENTROPY",
        "HIGH_LINE_LENGTH_RATIO",
        "HIGH_SYMBOL_DENSITY",
        "HIGH_WORD_REPETITION",
        "HIGH_CHARACTER_REPETITION",
        "LANGUAGE_NOT_ALLOWED",
        "EXACT_DUPLICATE",
        "FUZZY_DUPLICATE",
        "SEMANTIC_DUPLICATE",
        "CONTRADICTION",
        "PROCESSING_ERROR",
        "SCHEMA_INVALID",
    }
)

GATE_ERROR_CODE = "GATE_ERROR"


@dataclass
class GateOutcome:
    """Result of a custom gate check."""

    passed: bool
    reason_code: Optional[str] = None
    detail: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class Gate:
    """Base class for custom gates.  Override :meth:`check`."""

    name: str = "custom"
    reason_code: str = "CUSTOM_GATE_REJECTED"
    stage: str = "pre_dedup"

    def check(self, text: str, context: Dict[str, Any]) -> Union[GateOutcome, bool, str, None]:
        """Inspect ``text`` and return the verdict.

        ``context`` carries ``original_text``, ``pii_masked_count`` and
        ``source_metadata``.  Return ``True``/``None`` to pass, ``False`` to
        reject with the default reason, a ``str`` to reject with that detail,
        or a :class:`GateOutcome` for full control.
        """
        raise NotImplementedError


class FunctionGate(Gate):
    """Wrap a plain callable as a gate."""

    def __init__(
        self,
        name: str,
        func: Callable[[str, Dict[str, Any]], Union[GateOutcome, bool, str, None]],
        reason_code: str = "CUSTOM_GATE_REJECTED",
        stage: str = "pre_dedup",
    ) -> None:
        self.name = name
        self.reason_code = reason_code
        self.stage = stage
        self._func = func
        validate_gate(self)

    def check(self, text: str, context: Dict[str, Any]):
        return self._func(text, context)


def validate_gate(gate: Any) -> None:
    """Raise ``ValueError`` when ``gate`` does not satisfy the plugin contract."""
    if not callable(getattr(gate, "check", None)):
        raise ValueError("A gate must define a callable check(text, context) method.")
    name = getattr(gate, "name", None)
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            f"Invalid gate name {name!r}: use lowercase letters, digits, '_' or '-' "
            "(max 64 characters, starting with a letter)."
        )
    code = getattr(gate, "reason_code", None)
    if not isinstance(code, str) or not _CODE_RE.match(code):
        raise ValueError(
            f"Invalid reason_code {code!r} for gate {name!r}: use UPPER_SNAKE_CASE "
            "(3-64 characters)."
        )
    if code in RESERVED_REASON_CODES or code == GATE_ERROR_CODE:
        raise ValueError(f"reason_code {code!r} is reserved for built-in gates.")
    stage = getattr(gate, "stage", None)
    if stage not in STAGES:
        raise ValueError(f"Invalid stage {stage!r} for gate {name!r}; use one of {STAGES}.")


def normalize_outcome(gate: Any, raw: Any) -> GateOutcome:
    """Convert the loosely-typed return value of ``check`` into a ``GateOutcome``."""
    if isinstance(raw, GateOutcome):
        outcome = raw
    elif raw is None or raw is True:
        return GateOutcome(True)
    elif raw is False:
        outcome = GateOutcome(False)
    elif isinstance(raw, str):
        outcome = GateOutcome(False, detail=raw)
    else:
        return GateOutcome(
            False,
            reason_code=GATE_ERROR_CODE,
            detail=f"Gate {gate.name!r} returned unsupported value of type {type(raw).__name__}.",
        )
    if outcome.passed:
        return outcome
    if not outcome.reason_code:
        outcome.reason_code = gate.reason_code
    if not outcome.detail:
        outcome.detail = f"Rejected by custom gate {gate.name!r}."
    return outcome


def run_gate(gate: Any, text: str, context: Dict[str, Any]) -> GateOutcome:
    """Run one gate fail-closed: exceptions become ``GATE_ERROR`` rejections."""
    try:
        return normalize_outcome(gate, gate.check(text, context))
    except Exception as exc:  # noqa: BLE001 - plugin code is untrusted by definition
        return GateOutcome(
            False,
            reason_code=GATE_ERROR_CODE,
            detail=f"Gate {gate.name!r} raised {type(exc).__name__}: {exc}",
        )


def load_gate(spec: str) -> Gate:
    """Load a gate from a ``"package.module:attribute"`` specification.

    ``attribute`` may be a :class:`Gate` instance, a ``Gate`` subclass, or a
    zero-argument factory returning a gate.
    """
    module_name, sep, attr = spec.partition(":")
    if not sep or not module_name or not attr:
        raise ValueError(f"Gate spec {spec!r} must look like 'package.module:attribute'.")
    target = getattr(importlib.import_module(module_name), attr)
    gate = target() if isinstance(target, type) or (
        callable(target) and not callable(getattr(target, "check", None))
    ) else target
    validate_gate(gate)
    return cast(Gate, gate)


def discover_entry_point_gates() -> List[Gate]:
    """Instantiate every gate advertised under the ``taparash.gates`` entry point group."""
    from importlib import metadata

    try:
        eps = metadata.entry_points()
        selected: List[Any]
        if hasattr(eps, "select"):
            selected = list(eps.select(group="taparash.gates"))
        else:
            selected = []
    except Exception:  # noqa: BLE001
        return []
    gates: List[Gate] = []
    for ep in selected:
        target = ep.load()
        gate = target() if isinstance(target, type) or (
            callable(target) and not callable(getattr(target, "check", None))
        ) else target
        validate_gate(gate)
        gates.append(gate)
    return gates
