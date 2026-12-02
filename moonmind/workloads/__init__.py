"""Container workload contract helpers."""

from typing import TYPE_CHECKING

from moonmind.schemas.workload_models import (
    UnrestrictedContainerRequest,
    WorkloadGpuRequest,
    WorkloadResult,
)
from moonmind.workloads.container_security import structured_container_security_args
from moonmind.workloads.gpu import (
    GpuLaunchFailure,
    GpuQualificationRecord,
    build_gpu_qualification_record,
    classify_gpu_launch_failure,
    gpu_device_request_args,
)

_TOOL_BRIDGE_EXPORTS = frozenset(
    {
        "CONTAINER_JOB_TOOL_NAMES",
        "CONTAINER_RUN_JOB_TOOL",
        "build_container_job_tool_definition_payload",
        "is_container_job_tool",
    }
)

if TYPE_CHECKING:
    from moonmind.workloads.tool_bridge import (
        CONTAINER_JOB_TOOL_NAMES,
        CONTAINER_RUN_JOB_TOOL,
        build_container_job_tool_definition_payload,
        is_container_job_tool,
    )

def __getattr__(name: str) -> object:
    if name in _TOOL_BRIDGE_EXPORTS:
        from moonmind.workloads import tool_bridge

        value = getattr(tool_bridge, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "CONTAINER_JOB_TOOL_NAMES",
    "CONTAINER_RUN_JOB_TOOL",
    "GpuLaunchFailure",
    "GpuQualificationRecord",
    "UnrestrictedContainerRequest",
    "WorkloadGpuRequest",
    "WorkloadResult",
    "build_container_job_tool_definition_payload",
    "build_gpu_qualification_record",
    "classify_gpu_launch_failure",
    "gpu_device_request_args",
    "is_container_job_tool",
    "structured_container_security_args",
]
