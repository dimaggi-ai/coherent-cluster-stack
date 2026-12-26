"""Coherent-Cluster Stack: public integration hub for DIMAGGI AI infrastructure components."""

from __future__ import annotations

from coherent_cluster_stack.contracts import (
    VALID_EVIDENCE_CLASSES,
    FabricQualificationError,
    ToolGuardGate,
    ToolGuardViolation,
    validate_fabric_qualification_v1,
    validate_schemas_on_disk,
)
from coherent_cluster_stack.pipeline import (
    PIPELINE_STAGES,
    build_j1_qualified_request,
    build_j2_unqualified_request,
    run_stack_pipeline,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "PIPELINE_STAGES",
    "VALID_EVIDENCE_CLASSES",
    "FabricQualificationError",
    "ToolGuardGate",
    "ToolGuardViolation",
    "build_j1_qualified_request",
    "build_j2_unqualified_request",
    "run_stack_pipeline",
    "validate_fabric_qualification_v1",
    "validate_schemas_on_disk",
]
