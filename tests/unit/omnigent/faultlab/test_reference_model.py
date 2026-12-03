"""The reference state machine is an independent lifecycle oracle.

Source issue: MoonLadderStudios/MoonMind#3709 (acceptance criterion 3).

The reference model must not simply call the production reconciler; these tests
pin its independence (no reducer import) and its hand-written transition rules.
"""

from __future__ import annotations

import pytest

from tools.omnigent_faultlab import reference_model
from tools.omnigent_faultlab.reference_model import (
    IllegalTransitionError,
    ReferenceCommand,
    ReferenceModel,
    ReferencePhase,
)

_STANDALONE_REFERENCE_PROBE = r"""
import importlib.abc
import importlib.util
import sys


class RefuseProductionCode(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".", 1)[0] in {"moonmind", "tools", "api_service"}:
            raise ImportError(f"reference model reached {name}")
        return None


sys.meta_path.insert(0, RefuseProductionCode())
spec = importlib.util.spec_from_file_location("standalone_reference", sys.argv[1])
model_module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = model_module
spec.loader.exec_module(model_module)

model = model_module.ReferenceModel()
for command in model.expected_command_sequence():
    model.apply(command)
assert model.is_closed(), model.final_phase()
"""


def test_reference_model_runs_without_the_production_reducer(tmp_path):
    """Independence is behavioural: the oracle runs with production code absent."""

    import subprocess
    import sys

    probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _STANDALONE_REFERENCE_PROBE,
            reference_model.__file__,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr or probe.stdout


def test_expected_command_sequence_is_the_canonical_happy_path():
    model = ReferenceModel()
    assert model.expected_command_sequence() == (
        ReferenceCommand.ENSURE_PROFILE_LEASE,
        ReferenceCommand.ENSURE_HOST,
        ReferenceCommand.ENSURE_SESSION,
        ReferenceCommand.SUBMIT_TURN,
        ReferenceCommand.RECORD_TERMINAL,
        ReferenceCommand.HARVEST_EVIDENCE,
        ReferenceCommand.BEGIN_CLEANUP,
        ReferenceCommand.RELEASE_LEASES,
    )


def test_full_happy_path_reaches_closed():
    model = ReferenceModel()
    for command in model.expected_command_sequence():
        model.apply(command)
    assert model.is_closed()
    assert model.final_phase() == ReferencePhase.CLOSED
    assert model.terminal_outcome == "success"


def test_duplicate_submission_is_illegal():
    model = ReferenceModel()
    model.apply(ReferenceCommand.ENSURE_PROFILE_LEASE)
    model.apply(ReferenceCommand.ENSURE_HOST)
    model.apply(ReferenceCommand.ENSURE_SESSION)
    model.apply(ReferenceCommand.SUBMIT_TURN)
    with pytest.raises(IllegalTransitionError):
        model.apply(ReferenceCommand.SUBMIT_TURN)


def test_cleanup_before_evidence_is_illegal():
    model = ReferenceModel()
    for command in (
        ReferenceCommand.ENSURE_PROFILE_LEASE,
        ReferenceCommand.ENSURE_HOST,
        ReferenceCommand.ENSURE_SESSION,
        ReferenceCommand.SUBMIT_TURN,
        ReferenceCommand.RECORD_TERMINAL,
    ):
        model.apply(command)
    with pytest.raises(IllegalTransitionError):
        model.apply(ReferenceCommand.BEGIN_CLEANUP)


def test_release_before_cleanup_is_illegal():
    model = ReferenceModel()
    for command in (
        ReferenceCommand.ENSURE_PROFILE_LEASE,
        ReferenceCommand.ENSURE_HOST,
        ReferenceCommand.ENSURE_SESSION,
        ReferenceCommand.SUBMIT_TURN,
        ReferenceCommand.RECORD_TERMINAL,
        ReferenceCommand.HARVEST_EVIDENCE,
    ):
        model.apply(command)
    with pytest.raises(IllegalTransitionError):
        model.apply(ReferenceCommand.RELEASE_LEASES)


def test_desired_cancel_records_terminal_before_provisioning():
    model = ReferenceModel(desired_cancel=True)
    assert model.expected_command_sequence()[0] == ReferenceCommand.RECORD_TERMINAL
    model.apply(ReferenceCommand.RECORD_TERMINAL)
    assert model.terminal_outcome == "cancelled"
    with pytest.raises(IllegalTransitionError):
        model.apply(ReferenceCommand.SUBMIT_TURN)


def test_no_lease_run_expects_no_release():
    model = ReferenceModel(requires_profile_lease=False, requires_host=False)
    assert ReferenceCommand.RELEASE_LEASES not in model.expected_command_sequence()
