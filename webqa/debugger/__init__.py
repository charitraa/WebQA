"""Failure investigation.

Phase 4 provides the evidence layer: everything observed about a failure is
preserved in a bundle that later phases read. Root-cause analysis itself is
not implemented yet.
"""

from webqa.debugger.evidence import EvidenceBundle, write_bundle

__all__ = ["EvidenceBundle", "write_bundle"]
