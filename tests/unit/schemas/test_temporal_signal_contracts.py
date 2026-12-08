import pytest
from datetime import datetime, timezone
from pydantic import ValidationError

from moonmind.schemas.temporal_signal_contracts import (
    CancelSessionSignal,
    ChildStateChangedSignal,
    CompletionSignal,
    FinalizeSessionSignal,
    ReleaseSlotSignal,
    ReportCooldownSignal,
    RequestSlotSignal,
    RescheduleSignal,
    SlotAssignedSignal,
    SyncProfilesSignal,
)

def test_reschedule_signal_valid():
    data = {
        "scheduledFor": "2023-10-27T10:00:00Z"
    }
    model = RescheduleSignal.model_validate(data)
    assert model.scheduled_for == datetime(2023, 10, 27, 10, 0, 0, tzinfo=timezone.utc)

def test_request_slot_signal_valid():
    data = {
        "requesterWorkflowId": "wf-123",
        "runtimeId": "codex_cli",
        "priority": 10,
    }
    model = RequestSlotSignal.model_validate(data)
    assert model.requester_workflow_id == "wf-123"
    assert model.runtime_id == "codex_cli"
    assert model.priority == 10

def test_release_slot_signal_valid():
    data = {
        "requesterWorkflowId": "wf-123"
    }
    model = ReleaseSlotSignal.model_validate(data)
    assert model.requester_workflow_id == "wf-123"

def test_report_cooldown_signal_valid():
    data = {
        "requesterWorkflowId": "wf-123",
        "profileId": "prof-1",
        "cooldownSeconds": 60
    }
    model = ReportCooldownSignal.model_validate(data)
    assert model.requester_workflow_id == "wf-123"
    assert model.profile_id == "prof-1"
    assert model.cooldown_seconds == 60

def test_report_cooldown_signal_invalid_negative_cooldown():
    data = {
        "requesterWorkflowId": "wf-123",
        "profileId": "prof-1",
        "cooldownSeconds": -10
    }
    with pytest.raises(ValidationError):
        ReportCooldownSignal.model_validate(data)

def test_sync_profiles_signal_valid():
    model = SyncProfilesSignal.model_validate({})
    assert isinstance(model, SyncProfilesSignal)

def test_slot_assigned_signal_valid():
    data = {
        "profileId": "prof-1",
        "assignmentId": "ass-123"
    }
    model = SlotAssignedSignal.model_validate(data)
    assert model.profile_id == "prof-1"
    assert model.assignment_id == "ass-123"

def test_child_state_changed_signal_valid():
    data = {
        "childWorkflowId": "cwf-123",
        "status": "running"
    }
    model = ChildStateChangedSignal.model_validate(data)
    assert model.child_workflow_id == "cwf-123"
    assert model.status == "running"
    assert model.result_artifact_ref is None

    data_with_ref = {
        "childWorkflowId": "cwf-123",
        "status": "completed",
        "resultArtifactRef": "ref-789"
    }
    model2 = ChildStateChangedSignal.model_validate(data_with_ref)
    assert model2.result_artifact_ref == "ref-789"

def test_completion_signal_valid():
    data = {
        "status": "failed",
    }
    model = CompletionSignal.model_validate(data)
    assert model.status == "failed"
    assert model.result_artifact_ref is None

def test_finalize_session_signal_valid():
    model = FinalizeSessionSignal.model_validate({})
    assert isinstance(model, FinalizeSessionSignal)

def test_cancel_session_signal_valid():
    model = CancelSessionSignal.model_validate({})
    assert isinstance(model, CancelSessionSignal)
