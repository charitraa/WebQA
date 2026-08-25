"""Failure investigation.

Evidence collection (phase 4) preserves what a failure looked like; root-cause
analysis (phase 5) explains it, using the source and the dependency graph, and
labels every claim with the strength of the evidence behind it.
"""

from webqa.debugger.error_analyzer import analyse as analyse_signals
from webqa.debugger.evidence import EvidenceBundle, write_bundle
from webqa.debugger.models import (
    Confidence,
    FailureAnalysis,
    FailureSignal,
    RootCause,
    SignalKind,
)
from webqa.debugger.root_cause import RootCauseAnalyzer, analyse_result
from webqa.debugger.source_mapper import MappedFrame, SourceMapper

__all__ = [
    "Confidence",
    "EvidenceBundle",
    "FailureAnalysis",
    "FailureSignal",
    "MappedFrame",
    "RootCause",
    "RootCauseAnalyzer",
    "SignalKind",
    "SourceMapper",
    "analyse_result",
    "analyse_signals",
    "write_bundle",
]
