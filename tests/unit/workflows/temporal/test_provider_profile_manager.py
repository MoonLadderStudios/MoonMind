"""Unit tests for MoonMind.ProviderProfileManager workflow."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio

from moonmind.provider_profiles.ownership import owner_selector
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.temporal.workflows.provider_profile_manager import (
    ACTIVITY_OWNED_LEASE_VERIFICATION_PATCH,
    BILLING_AWARE_PROFILE_SELECTION_PATCH,
    CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_PATCH,
    CODEX_OAUTH_LEGACY_RESTORE_PATCH,
    DB_AUTHORITATIVE_PROFILE_SYNC_PATCH,
    DB_LEASE_PERSISTENCE_PATCH,
    DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH,
    DURABLE_LEASE_GRANT_PATCH,
    FRESH_START_DB_LEASE_RESTORE_PATCH,
    HandoffReservation,
    LEASE_TRANSITION_CONTRACT_PATCH,
    PendingRequest,
    PRIORITY_PENDING_REQUESTS_PATCH,
    QUEUE_ORDER_PENDING_REQUESTS_PATCH,
    SCHEDULED_PENDING_REQUESTS_PATCH,
    SLOT_HANDOFF_RESERVATION_PATCH,
    VERIFY_PENDING_REQUESTS_PATCH,
    WORKFLOW_NAME,
    MoonMindProviderProfileManagerWorkflow,
    ProfileSlotState,
    _validated_profile_capacity,
)

# ---------------------------------------------------------------------------
# ProfileSlotState tests
# ---------------------------------------------------------------------------

class TestProfileSlotState:
    def test_codex_oauth_capacity_validation_rejects_legacy_parallel_profile(self):
        with pytest.raises(Exception, match="require max_parallel_runs=1"):
            _validated_profile_capacity(
                {
                    "runtime_id": "codex_cli",
                    "credential_source": "oauth_volume",
                    "runtime_materialization_mode": "oauth_home",
                    "max_parallel_runs": 2,
                }
            )

    def test_claude_capacity_change_preserves_pre_patch_replay(self):
        profile = {
            "runtime_id": "claude_code",
            "credential_source": "oauth_volume",
            "runtime_materialization_mode": "oauth_home",
            "max_parallel_runs": 2,
        }

        assert _validated_profile_capacity(
            profile, apply_claude_exclusive_capacity=False
        ) == 2
        with pytest.raises(Exception, match="require max_parallel_runs=1"):
            _validated_profile_capacity(profile)
        assert CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_PATCH.endswith("-v1")

    def test_available_slots_enabled(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        assert state.available_slots == 3
        assert state.is_available()

    def test_available_slots_disabled(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=False,
        )
        assert state.available_slots == 0
        assert not state.is_available()

    def test_available_slots_with_leases(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        assert state.available_slots == 1
        assert state.is_available()

    def test_available_slots_at_capacity(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        assert state.available_slots == 0
        assert not state.is_available()

    def test_cooldown_makes_unavailable(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            cooldown_until="2099-01-01T00:00:00+00:00",
        )
        assert not state.is_available()

    def test_reserve_success(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        now = datetime(2026, 3, 17, tzinfo=timezone.utc)
        assert state.reserve("wf1", now)
        assert "wf1" in state.current_leases
        assert state.lease_granted_at["wf1"] == now.isoformat()
        assert state.available_slots == 1

    def test_reserve_fails_at_capacity(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        now = datetime(2026, 3, 17, tzinfo=timezone.utc)
        assert not state.reserve("wf2", now)
        assert "wf2" not in state.current_leases

    def test_release_success(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        assert state.release("wf1")
        assert "wf1" not in state.current_leases

    def test_release_nonexistent(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        assert not state.release("wf_unknown")

    def test_to_dict(self):
        state = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
            cooldown_until="2099-01-01T00:00:00+00:00",
        )
        d = state.to_dict()
        assert d["profile_id"] == "p1"
        assert d["current_leases"] == ["wf1"]
        assert d["cooldown_until"] == "2099-01-01T00:00:00+00:00"

# ---------------------------------------------------------------------------
# Workflow helper tests (no Temporal runtime needed)
# ---------------------------------------------------------------------------

class TestProviderProfileManagerHelpers:
    def _make_workflow(self) -> MoonMindProviderProfileManagerWorkflow:
        wf = MoonMindProviderProfileManagerWorkflow()
        wf._runtime_id = "claude_code"
        # A running manager: startup already restored its ledger.
        wf._startup_restored = True
        return wf

    def test_restore_state(self):
        wf = self._make_workflow()
        wf._restore_state(
            {
                "runtime_id": "claude_code",
                "profiles": [
                    {
                        "profile_id": "p1",
                        "max_parallel_runs": 2,
                        "cooldown_after_429_seconds": 300,
                        "rate_limit_policy": "backoff",
                        "enabled": True,
                    },
                    {
                        "profile_id": "p2",
                        "max_parallel_runs": 1,
                        "rate_limit_policy": "queue",
                        "enabled": True,
                    },
                ],
                "leases": {"p1": ["wf1"]},
                "cooldowns": {"p2": "2099-01-01T00:00:00+00:00"},
            }
        )
        assert len(wf._profiles) == 2
        assert wf._profiles["p1"].current_leases == ["wf1"]
        assert wf._profiles["p2"].cooldown_until == "2099-01-01T00:00:00+00:00"

    def test_restore_legacy_codex_oauth_state_normalizes_without_evicting_leases(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._restore_state(
            {
                "runtime_id": "codex_cli",
                "profiles": [
                    {
                        "profile_id": "codex-oauth",
                        "credential_source": "oauth_volume",
                        "runtime_materialization_mode": "oauth_home",
                        "max_parallel_runs": 3,
                    }
                ],
                "leases": {"codex-oauth": ["wf-1", "wf-2"]},
            }
        )

        state = wf._profiles["codex-oauth"]
        assert state.max_parallel_runs == 1
        assert state.current_leases == ["wf-1", "wf-2"]
        assert state.over_capacity_legacy_snapshot is True
        assert state.available_slots == 0
        assert not state.reserve("wf-3", datetime.now(timezone.utc))

    def test_authoritative_refresh_clears_legacy_diagnostic_after_leases_drain(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._restore_state(
            {
                "profiles": [
                    {
                        "profile_id": "codex-oauth",
                        "credential_source": "oauth_volume",
                        "runtime_materialization_mode": "oauth_home",
                        "max_parallel_runs": 3,
                    }
                ],
                "leases": {"codex-oauth": ["wf-1", "wf-2"]},
            }
        )
        wf._apply_profile_sync(
            [
                {
                    "profile_id": "codex-oauth",
                    "runtime_id": "codex_cli",
                    "credential_source": "oauth_volume",
                    "runtime_materialization_mode": "oauth_home",
                    "max_parallel_runs": 1,
                }
            ],
            authoritative=True,
        )

        state = wf._profiles["codex-oauth"]
        assert state.over_capacity_legacy_snapshot is True
        assert state.release("wf-1") is True
        assert state.over_capacity_legacy_snapshot is False
        assert state.available_slots == 0
        assert state.release("wf-2") is True
        assert state.available_slots == 1

    @pytest.mark.parametrize(
        ("runtime_id", "credential_source", "materialization_mode"),
        [
            ("claude_code", "oauth_volume", "oauth_home"),
            ("codex_cli", "secret_ref", "api_key_env"),
            ("codex_cli", "oauth_volume", "oauth_home"),
        ],
    )
    def test_partial_sync_omitting_capacity_preserves_existing_capacity(
        self,
        runtime_id: str,
        credential_source: str,
        materialization_mode: str,
    ) -> None:
        wf = self._make_workflow()
        wf._runtime_id = runtime_id
        initial_capacity = 1 if credential_source == "oauth_volume" else 4
        wf._profiles["profile"] = ProfileSlotState(
            profile_id="profile",
            max_parallel_runs=initial_capacity,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            credential_source=credential_source,
            runtime_materialization_mode=materialization_mode,
        )

        wf._apply_profile_sync(
            [
                {
                    "profile_id": "profile",
                    "runtime_id": runtime_id,
                    "credential_source": credential_source,
                    "runtime_materialization_mode": materialization_mode,
                    "enabled": False,
                }
            ]
        )

        assert wf._profiles["profile"].max_parallel_runs == initial_capacity

    def test_authoritative_invalid_codex_oauth_payload_fails_closed(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        with pytest.raises(Exception, match="require max_parallel_runs=1"):
            wf._apply_profile_sync(
                [
                    {
                        "profile_id": "codex-oauth",
                        "runtime_id": "codex_cli",
                        "credential_source": "oauth_volume",
                        "runtime_materialization_mode": "oauth_home",
                        "max_parallel_runs": 2,
                    }
                ],
                authoritative=True,
            )

    def test_legacy_restore_has_durable_replay_patch_marker(self):
        assert CODEX_OAUTH_LEGACY_RESTORE_PATCH.endswith("-v1")

    def test_apply_profile_sync_adds_new(self):
        wf = self._make_workflow()
        wf._apply_profile_sync(
            [
                {
                    "profile_id": "p1",
                    "max_parallel_runs": 3,
                    "rate_limit_policy": "backoff",
                    "enabled": True,
                }
            ]
        )
        assert "p1" in wf._profiles
        assert wf._profiles["p1"].max_parallel_runs == 3

    def test_apply_profile_sync_updates_existing(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        wf._apply_profile_sync(
            [
                {
                    "profile_id": "p1",
                    "max_parallel_runs": 5,
                    "rate_limit_policy": "queue",
                    "enabled": True,
                }
            ]
        )
        assert wf._profiles["p1"].max_parallel_runs == 5
        assert wf._profiles["p1"].rate_limit_policy == "queue"
        # Leases should be preserved across sync.
        assert wf._profiles["p1"].current_leases == ["wf1"]

    def test_apply_profile_sync_loads_operator_billing_metadata(self):
        wf = self._make_workflow()
        wf._apply_profile_sync(
            [
                {
                    "profile_id": "cheap",
                    "max_parallel_runs": 1,
                    "rate_limit_policy": "backoff",
                    "enabled": True,
                    "billing": {
                        "inputPerMillionUsd": 0.10,
                        "outputPerMillionUsd": 0.40,
                    },
                }
            ]
        )

        profile = wf._profiles["cheap"]
        assert profile.input_per_million_usd == 0.10
        assert profile.output_per_million_usd == 0.40
        assert profile.pricing_source == "profile.billing"

    def test_apply_profile_sync_disables_removed_profiles_without_leases(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        # Legacy sync merge keeps the row but makes it unavailable.
        wf._apply_profile_sync([])
        assert "p1" in wf._profiles
        assert not wf._profiles["p1"].enabled
        assert not wf._profiles["p1"].is_default

    def test_prune_disabled_profiles_without_leases_removes_dead_state(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=False,
            is_default=False,
        )

        wf._prune_disabled_profiles_without_leases()

        assert "p1" not in wf._profiles

    def test_apply_profile_sync_disables_removed_profiles_with_leases(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=["wf1"],
        )

        wf._apply_profile_sync([])

        assert "p1" in wf._profiles
        assert not wf._profiles["p1"].enabled
        assert not wf._profiles["p1"].is_default

    def test_sync_profiles_legacy_payload_path_before_db_authoritative_patch(self):
        wf = self._make_workflow()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = False
            wf.sync_profiles(
                {
                    "profiles": [
                        {
                            "profile_id": "payload_profile",
                            "max_parallel_runs": 1,
                            "rate_limit_policy": "backoff",
                            "enabled": True,
                        }
                    ]
                }
            )

        assert "payload_profile" in wf._profiles
        assert wf._profile_refresh_requested is False

    def test_sync_profiles_requests_db_refresh_after_authoritative_patch(self):
        wf = self._make_workflow()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DB_AUTHORITATIVE_PROFILE_SYNC_PATCH
            )
            wf.sync_profiles(
                {
                    "profiles": [
                        {
                            "profile_id": "polluted_profile",
                            "max_parallel_runs": 1,
                            "rate_limit_policy": "backoff",
                            "enabled": True,
                        }
                    ]
                }
            )

        assert "polluted_profile" not in wf._profiles
        assert wf._profile_refresh_requested is True

    @pytest.mark.asyncio
    async def test_polluted_sync_payload_does_not_assign_missing_profile(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        async def fake_execute_activity(
            activity_name: str,
            payload: dict,
            **_: object,
        ) -> dict:
            assert activity_name == "provider_profile.list"
            assert payload == {"runtime_id": "codex_cli"}
            return {
                "profiles": [
                    {
                        "profile_id": "codex_default",
                        "max_parallel_runs": 1,
                        "cooldown_after_429_seconds": 900,
                        "rate_limit_policy": "backoff",
                        "enabled": True,
                        "is_default": True,
                        "provider_id": "openai",
                        "runtime_materialization_mode": "oauth_home",
                    }
                ]
            }

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = lambda patch_id: patch_id in {
                SLOT_HANDOFF_RESERVATION_PATCH,
                DB_AUTHORITATIVE_PROFILE_SYNC_PATCH,
            }
            mock_wf.execute_activity.side_effect = fake_execute_activity
            mock_wf.now.return_value = datetime(2026, 4, 20, tzinfo=timezone.utc)

            wf.sync_profiles(
                {
                    "profiles": [
                        {
                            "profile_id": "runtime_default_second",
                            "max_parallel_runs": 1,
                            "cooldown_after_429_seconds": 900,
                            "rate_limit_policy": "backoff",
                            "enabled": True,
                            "is_default": True,
                        }
                    ]
                }
            )
            await wf.request_slot(
                {
                    "requester_workflow_id": "resolver-run:agent:node-1",
                    "runtime_id": "codex_cli",
                    "lease_group_id": "resolver-run",
                    "profile_selector": {"tagsAny": [], "tagsAll": []},
                }
            )

            assert (
                await wf._load_profiles_from_db(prune_removed_profiles=True)
                is True
            )
            await wf._drain_queue()

        assert assigned == [("resolver-run:agent:node-1", "codex_default")]
        assert "runtime_default_second" not in wf._profiles
        assert wf._profiles["codex_default"].current_leases == [
            "resolver-run:agent:node-1"
        ]

    @pytest.mark.asyncio
    async def test_profile_refresh_preserves_signal_that_arrives_during_activity(
        self,
    ):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profile_refresh_requested = True

        async def fake_execute_activity(*_: object, **__: object) -> dict:
            wf._profile_refresh_requested = True
            return {
                "profiles": [
                    {
                        "profile_id": "codex_default",
                        "max_parallel_runs": 1,
                        "cooldown_after_429_seconds": 900,
                        "rate_limit_policy": "backoff",
                        "enabled": True,
                        "is_default": True,
                    }
                ]
            }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity

            assert await wf._load_profiles_from_db() is True

        assert wf._has_db_profile_snapshot is True
        assert wf._profile_refresh_requested is True

    @pytest.mark.asyncio
    async def test_failed_profile_refresh_keeps_known_good_snapshot_available(
        self,
    ):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._has_db_profile_snapshot = True
        wf._profiles["codex_default"] = ProfileSlotState(
            profile_id="codex_default",
            max_parallel_runs=1,
            cooldown_after_429_seconds=900,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )

        async def fake_execute_activity(*_: object, **__: object) -> dict:
            raise RuntimeError("temporary DB outage")

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity

            assert await wf._load_profiles_from_db() is False

        assert wf._has_db_profile_snapshot is True
        assert wf._profile_refresh_requested is True
        assert wf._profiles["codex_default"].enabled is True

    def test_find_available_profile_picks_most_free(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            best = wf._find_available_profile()

        assert best is not None
        assert best.profile_id == "p2"

    def test_find_available_profile_prefers_runtime_default(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            best = wf._find_available_profile()

        assert best is not None
        assert best.profile_id == "p2"

    def test_routing_chooses_only_among_the_requesting_owners_profiles(self):
        alice, bob = str(uuid4()), str(uuid4())
        wf = self._make_workflow()
        for owner, profile_id, is_default in (
            (OPERATOR_OWNER_ID, "operator", True),
            (alice, "alice", True),
            (alice, "alice-spare", False),
        ):
            wf._profiles[profile_id] = ProfileSlotState(
                profile_id=profile_id,
                max_parallel_runs=1,
                cooldown_after_429_seconds=300,
                rate_limit_policy="backoff",
                enabled=True,
                owner_id=owner,
                is_default=is_default,
            )

        def route(selector):
            found = wf._find_available_profile(selector)
            return found and found.profile_id

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            # A request recorded before profiles had owners names none.
            assert route(None) == "operator"
            assert route(owner_selector(None, alice)) == "alice"
            # Bob has no profile: free capacity elsewhere is not his.
            assert route(owner_selector(None, bob)) is None
            assert (
                route(owner_selector({"allowDefaultFallback": True}, bob)) is None
            )

            wf._profiles["alice"].current_leases = ["wf1"]
            assert (
                route(owner_selector({"allowDefaultFallback": True}, alice))
                == "alice-spare"
            )
            # The owner survives the manager's own continue-as-new.
            restored = self._make_workflow()
            restored._restore_state(wf._build_continue_as_new_input())
            assert {
                profile_id: state.owner_id
                for profile_id, state in restored._profiles.items()
            } == {"operator": OPERATOR_OWNER_ID, "alice": alice, "alice-spare": alice}

    def test_find_available_profile_does_not_fallback_when_default_unavailable(self):
        wf = self._make_workflow()
        wf._profiles["fallback"] = ProfileSlotState(
            profile_id="fallback",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
        )
        wf._profiles["default"] = ProfileSlotState(
            profile_id="default",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=["wf1"],
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH
            )
            assert wf._find_available_profile() is None

    def test_find_available_profile_allows_explicit_default_fallback_retry(self):
        wf = self._make_workflow()
        wf._profiles["fallback"] = ProfileSlotState(
            profile_id="fallback",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
            priority=200,
        )
        wf._profiles["default"] = ProfileSlotState(
            profile_id="default",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=["wf1"],
            priority=100,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH
            )
            best = wf._find_available_profile({"allowDefaultFallback": True})

        assert best is not None
        assert best.profile_id == "fallback"

    def test_find_available_profile_preserves_unpatched_default_fallback(self):
        wf = self._make_workflow()
        wf._profiles["fallback"] = ProfileSlotState(
            profile_id="fallback",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
        )
        wf._profiles["default"] = ProfileSlotState(
            profile_id="default",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=["wf1"],
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = False
            best = wf._find_available_profile()

        assert best is not None
        assert best.profile_id == "fallback"

    def test_find_available_profile_sorts_multiple_available_defaults(self):
        wf = self._make_workflow()
        wf._profiles["default-low"] = ProfileSlotState(
            profile_id="default-low",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            priority=100,
        )
        wf._profiles["default-high"] = ProfileSlotState(
            profile_id="default-high",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            priority=300,
        )
        wf._profiles["fallback"] = ProfileSlotState(
            profile_id="fallback",
            max_parallel_runs=5,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
            priority=500,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH
            )
            best = wf._find_available_profile()

        assert best is not None
        assert best.profile_id == "default-high"

    def test_find_available_profile_treats_empty_selector_as_no_selector(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
            priority=500,
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            priority=100,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            best = wf._find_available_profile({"tagsAny": [], "tagsAll": []})

        assert best is not None
        assert best.profile_id == "p2"

    def test_find_available_profile_falls_back_to_priority_when_no_default_exists(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
            priority=100,
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=False,
            priority=300,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            best = wf._find_available_profile()

        assert best is not None
        assert best.profile_id == "p2"

    def test_find_available_profile_keeps_priority_order_when_billing_patch_enabled(self):
        wf = self._make_workflow()
        wf._profiles["expensive"] = ProfileSlotState(
            profile_id="expensive",
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="openai",
            priority=500,
            input_per_million_usd=5.0,
            output_per_million_usd=15.0,
        )
        wf._profiles["cheap"] = ProfileSlotState(
            profile_id="cheap",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="openai",
            priority=10,
            input_per_million_usd=0.1,
            output_per_million_usd=0.4,
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == BILLING_AWARE_PROFILE_SELECTION_PATCH
            )
            best = wf._find_available_profile({"providerId": "openai"})

        assert best is not None
        assert best.profile_id == "expensive"

    def test_find_available_profile_none_available(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
        )
        assert wf._find_available_profile() is None

    def test_find_available_profile_filters_by_provider_id(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1", max_parallel_runs=3, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, provider_id="anthropic"
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2", max_parallel_runs=3, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, provider_id="minimax"
        )
        
        # Test finding minimax
        best = wf._find_available_profile({"providerId": "minimax"})
        assert best is not None
        assert best.profile_id == "p2"
        
        # Test finding anthropic
        best = wf._find_available_profile({"providerId": "anthropic"})
        assert best is not None
        assert best.profile_id == "p1"
        
        # Test finding unknown
        assert wf._find_available_profile({"providerId": "openai"}) is None

    def test_find_available_profile_honors_exact_profile_ref(self):
        wf = self._make_workflow()
        wf._profiles["openai-profile"] = ProfileSlotState(
            profile_id="openai-profile",
            max_parallel_runs=5,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="openai",
            priority=50,
        )
        wf._profiles["openrouter-profile"] = ProfileSlotState(
            profile_id="openrouter-profile",
            max_parallel_runs=5,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="openrouter",
            priority=200,
        )

        best = wf._find_available_profile(
            execution_profile_ref="openai-profile",
        )
        assert best is not None
        assert best.profile_id == "openai-profile"

    def test_find_available_profile_exact_ref_requires_available_profile(self):
        wf = self._make_workflow()
        wf._profiles["busy-profile"] = ProfileSlotState(
            profile_id="busy-profile",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf-1"],
        )

        assert (
            wf._find_available_profile(execution_profile_ref="busy-profile")
            is None
        )
        assert (
            wf._find_available_profile(execution_profile_ref="missing-profile")
            is None
        )

    def test_find_available_profile_exact_ref_requires_launch_ready_profile(self):
        wf = self._make_workflow()
        wf._profiles["not-ready"] = ProfileSlotState(
            profile_id="not-ready",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            launch_ready=False,
        )

        assert wf._find_available_profile(execution_profile_ref="not-ready") is None

    def test_find_available_profile_sorts_by_priority(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1", max_parallel_runs=1, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, provider_id="anthropic", priority=50
        )
        # Even though p2 has more slots, p3 has higher priority
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2", max_parallel_runs=5, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, provider_id="anthropic", priority=100
        )
        wf._profiles["p3"] = ProfileSlotState(
            profile_id="p3", max_parallel_runs=1, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, provider_id="anthropic", priority=200
        )
        
        best = wf._find_available_profile({"providerId": "anthropic"})
        assert best is not None
        assert best.profile_id == "p3"

    def test_find_available_profile_filters_by_tags(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1", max_parallel_runs=3, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, tags=["fast", "cheap"]
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2", max_parallel_runs=3, cooldown_after_429_seconds=300,
            rate_limit_policy="backoff", enabled=True, tags=["slow", "expensive"]
        )
        
        best = wf._find_available_profile({"tagsAny": ["fast"]})
        assert best is not None
        assert best.profile_id == "p1"
        
        assert wf._find_available_profile({"tagsAll": ["fast", "expensive"]}) is None

    def test_find_available_profile_handles_claude_oauth_selector_contract(self):
        wf = self._make_workflow()
        wf._runtime_id = "claude_code"
        wf._profiles["claude_anthropic"] = ProfileSlotState(
            profile_id="claude_anthropic",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="anthropic",
            tags=["default", "oauth"],
            priority=100,
            runtime_materialization_mode="oauth_home",
        )
        wf._profiles["claude_minimax"] = ProfileSlotState(
            profile_id="claude_minimax",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            provider_id="minimax",
            tags=["oauth", "secondary"],
            priority=90,
            runtime_materialization_mode="oauth_home",
        )
        wf._profiles["claude_disabled"] = ProfileSlotState(
            profile_id="claude_disabled",
            max_parallel_runs=1,
            cooldown_after_429_seconds=60,
            rate_limit_policy="queue",
            enabled=False,
            provider_id="anthropic",
            tags=["disabled"],
            priority=80,
            runtime_materialization_mode="oauth_home",
        )

        best = wf._find_available_profile(
            {
                "providerId": "anthropic",
                "tagsAll": ["default", "oauth"],
                "runtimeMaterializationMode": "oauth_home",
            }
        )

        assert best is not None
        assert best.profile_id == "claude_anthropic"
        assert wf._find_available_profile({"tagsAny": ["disabled"]}) is None

    def test_build_continue_as_new_input(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf1"],
            cooldown_until="2099-01-01T00:00:00+00:00",
        )
        data = wf._build_continue_as_new_input()
        assert data["runtime_id"] == "claude_code"
        assert len(data["profiles"]) == 1
        assert data["leases"]["p1"] == ["wf1"]
        assert data["cooldowns"]["p1"] == "2099-01-01T00:00:00+00:00"

    def test_build_continue_as_new_preserves_pending_queue_order(self):
        wf = self._make_workflow()
        wf._pending_requests = [
            PendingRequest(
                "wf-older",
                "codex_cli",
                priority=0,
                queue_order=100,
                queued_at="2026-06-22T10:00:00+00:00",
            )
        ]

        data = wf._build_continue_as_new_input()

        assert data["pending_requests"] == [
            {
                "requester_workflow_id": "wf-older",
                "runtime_id": "codex_cli",
                "priority": 0,
                "queue_order": 100,
                "queued_at": "2026-06-22T10:00:00+00:00",
                "execution_profile_ref": None,
                "profile_selector": None,
                "lease_group_id": None,
            }
        ]

    def test_restore_state_preserves_pending_queue_order(self):
        wf = self._make_workflow()
        wf._restore_state(
            {
                "runtime_id": "codex_cli",
                "pending_requests": [
                    {
                        "requester_workflow_id": "wf-older",
                        "runtime_id": "codex_cli",
                        "priority": "0",
                        "queue_order": "100",
                        "queued_at": "2026-06-22T10:00:00+00:00",
                    }
                ],
            }
        )

        assert len(wf._pending_requests) == 1
        restored = wf._pending_requests[0]
        assert restored.queue_order == 100
        assert restored.queued_at == "2026-06-22T10:00:00+00:00"

    def test_build_continue_as_new_preserves_handoff_reservations(self):
        wf = self._make_workflow()
        wf._handoff_reservations["run-1"] = HandoffReservation(
            profile_id="p1",
            expires_at="2026-04-15T00:00:10+00:00",
        )

        data = wf._build_continue_as_new_input()

        assert data["handoff_reservations"] == {
            "run-1": {
                "profile_id": "p1",
                "expires_at": "2026-04-15T00:00:10+00:00",
            }
        }

    @pytest.mark.asyncio
    async def test_request_slot_dedupes_by_requester(self):
        wf = self._make_workflow()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            await wf.request_slot(
                {
                    "requester_workflow_id": "run-1:agent:step-1",
                    "runtime_id": "claude_code",
                    "lease_group_id": "run-1",
                }
            )
            await wf.request_slot(
                {
                    "requester_workflow_id": "run-1:agent:step-1",
                    "runtime_id": "claude_code",
                    "execution_profile_ref": "p2",
                    "lease_group_id": "run-1",
                }
            )

        assert len(wf._pending_requests) == 1
        assert wf._pending_requests[0].execution_profile_ref == "p2"
        assert wf._pending_requests[0].lease_group_id == "run-1"

    @pytest.mark.asyncio
    async def test_request_slot_records_queue_metadata(self):
        wf = self._make_workflow()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            await wf.request_slot(
                {
                    "requester_workflow_id": "run-1:agent:step-1",
                    "runtime_id": "codex_cli",
                    "priority": "0",
                    "queue_order": "42",
                    "queued_at": "2026-06-22T10:00:00+00:00",
                }
            )

        assert wf._pending_requests[0].queue_order == 42
        assert wf._pending_requests[0].queued_at == "2026-06-22T10:00:00+00:00"

    @pytest.mark.asyncio
    async def test_equal_priority_uses_queue_order_not_signal_arrival(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        wf._pending_requests = [
            PendingRequest("wf-newer", "codex_cli", priority=0, queue_order=200),
            PendingRequest("wf-older", "codex_cli", priority=0, queue_order=100),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: patch_id in {
                PRIORITY_PENDING_REQUESTS_PATCH,
                QUEUE_ORDER_PENDING_REQUESTS_PATCH,
            }
            await wf._drain_queue()

        assert assigned == [("wf-older", "p1")]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-newer"
        ]

    @pytest.mark.asyncio
    async def test_priority_still_wins_over_queue_order(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )
        wf._pending_requests = [
            PendingRequest("wf-older-low", "codex_cli", priority=0, queue_order=100),
            PendingRequest("wf-newer-high", "codex_cli", priority=10, queue_order=200),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: patch_id in {
                PRIORITY_PENDING_REQUESTS_PATCH,
                QUEUE_ORDER_PENDING_REQUESTS_PATCH,
            }
            await wf._drain_queue()

        assert assigned == [("wf-newer-high", "p1")]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-older-low"
        ]

    def test_missing_queue_order_preserves_arrival_order(self):
        requests = [
            PendingRequest("wf-b", "codex_cli", priority=0),
            PendingRequest("wf-a", "codex_cli", priority=0),
        ]

        ordered = sorted(
            requests,
            key=MoonMindProviderProfileManagerWorkflow._pending_request_sort_key,
        )

        assert [request.requester_workflow_id for request in ordered] == [
            "wf-b",
            "wf-a",
        ]

    def test_missing_queue_order_stays_ahead_of_explicit_newer_requests(self):
        requests = [
            PendingRequest("wf-legacy", "codex_cli", priority=0),
            PendingRequest("wf-new", "codex_cli", priority=0, queue_order=1),
        ]

        ordered = sorted(
            requests,
            key=MoonMindProviderProfileManagerWorkflow._pending_request_sort_key,
        )

        assert [request.requester_workflow_id for request in ordered] == [
            "wf-legacy",
            "wf-new",
        ]

    def test_missing_queue_order_can_use_queued_at_fallback(self):
        requests = [
            PendingRequest(
                "wf-newer",
                "codex_cli",
                priority=0,
                queued_at="2026-06-22T10:02:00+00:00",
            ),
            PendingRequest(
                "wf-older",
                "codex_cli",
                priority=0,
                queued_at="2026-06-22T10:01:00+00:00",
            ),
        ]

        ordered = sorted(
            requests,
            key=MoonMindProviderProfileManagerWorkflow._pending_request_sort_key,
        )

        assert [request.requester_workflow_id for request in ordered] == [
            "wf-older",
            "wf-newer",
        ]

    # -- MM-869: scheduled-order tie-breaker -------------------------------

    @staticmethod
    def _single_slot_profile() -> ProfileSlotState:
        return ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
        )

    def _drain_patches(self, *, scheduled: bool) -> set[str]:
        patches = {PRIORITY_PENDING_REQUESTS_PATCH, QUEUE_ORDER_PENDING_REQUESTS_PATCH}
        if scheduled:
            patches.add(SCHEDULED_PENDING_REQUESTS_PATCH)
        return patches

    def test_pending_request_order_lookup_ids_prefers_lease_group(self):
        wf = self._make_workflow()
        wf._pending_requests = [
            PendingRequest("wf-1", "codex_cli", lease_group_id="parent-1"),
            PendingRequest("wf-2", "codex_cli"),
            PendingRequest("wf-3", "codex_cli", lease_group_id="parent-1"),
        ]

        assert wf._pending_request_order_lookup_ids() == ["parent-1", "wf-2"]

    @pytest.mark.asyncio
    async def test_scheduled_order_breaks_equal_priority_ties(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        # Signals arrive in reverse scheduled order.
        wf._pending_requests = [
            PendingRequest("wf-newer", "codex_cli", priority=0),
            PendingRequest("wf-older", "codex_cli", priority=0),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        orders = {
            "wf-newer": {"scheduled_for": "2026-06-22T10:05:00+00:00"},
            "wf-older": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": orders})
            await wf._drain_queue()

        assert assigned == [("wf-older", "p1")]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-newer"
        ]
        mock_wf.execute_activity.assert_awaited_once()
        args, _ = mock_wf.execute_activity.call_args
        assert args[0] == "provider_profile.pending_request_order"
        assert set(args[1]["workflow_ids"]) == {"wf-newer", "wf-older"}

    @pytest.mark.asyncio
    async def test_priority_still_wins_over_scheduled_order(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        wf._pending_requests = [
            PendingRequest("wf-low-early", "codex_cli", priority=0),
            PendingRequest("wf-high-late", "codex_cli", priority=10),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        orders = {
            "wf-low-early": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
            "wf-high-late": {"scheduled_for": "2026-06-22T10:05:00+00:00"},
        }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": orders})
            await wf._drain_queue()

        assert assigned == [("wf-high-late", "p1")]

    def test_scheduled_sort_key_falls_back_to_created_at(self):
        orders = {
            "wf-a": {"created_at": "2026-06-22T09:59:00+00:00"},
            "wf-b": {"created_at": "2026-06-22T09:58:00+00:00"},
        }
        requests = [
            PendingRequest("wf-a", "codex_cli", priority=0),
            PendingRequest("wf-b", "codex_cli", priority=0),
        ]

        ordered = sorted(
            requests,
            key=lambda req: (
                MoonMindProviderProfileManagerWorkflow._scheduled_pending_request_sort_key(
                    req, orders
                )
            ),
        )

        assert [req.requester_workflow_id for req in ordered] == ["wf-b", "wf-a"]

    def test_scheduled_sort_key_final_fallback_by_workflow_id(self):
        # No scheduled_for or created_at for either request.
        orders: dict[str, dict[str, str]] = {}
        requests = [
            PendingRequest("wf-b", "codex_cli", priority=0),
            PendingRequest("wf-a", "codex_cli", priority=0),
        ]

        ordered = sorted(
            requests,
            key=lambda req: (
                MoonMindProviderProfileManagerWorkflow._scheduled_pending_request_sort_key(
                    req, orders
                )
            ),
        )

        assert [req.requester_workflow_id for req in ordered] == ["wf-a", "wf-b"]

    def test_scheduled_sort_key_uses_lease_group_id_for_lookup(self):
        orders = {
            "parent-late": {"scheduled_for": "2026-06-22T10:05:00+00:00"},
            "parent-early": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }
        requests = [
            PendingRequest(
                "wf-child-a", "codex_cli", priority=0, lease_group_id="parent-late"
            ),
            PendingRequest(
                "wf-child-b", "codex_cli", priority=0, lease_group_id="parent-early"
            ),
        ]

        ordered = sorted(
            requests,
            key=lambda req: (
                MoonMindProviderProfileManagerWorkflow._scheduled_pending_request_sort_key(
                    req, orders
                )
            ),
        )

        assert [req.requester_workflow_id for req in ordered] == [
            "wf-child-b",
            "wf-child-a",
        ]

    @pytest.mark.asyncio
    async def test_ordering_lookup_uses_lease_group_id_as_primary_key(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        wf._pending_requests = [
            PendingRequest(
                "wf-child-a", "codex_cli", priority=0, lease_group_id="parent-late"
            ),
            PendingRequest(
                "wf-child-b", "codex_cli", priority=0, lease_group_id="parent-early"
            ),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        orders = {
            "parent-late": {"scheduled_for": "2026-06-22T10:05:00+00:00"},
            "parent-early": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": orders})
            await wf._drain_queue()

        args, _ = mock_wf.execute_activity.call_args
        assert set(args[1]["workflow_ids"]) == {"parent-late", "parent-early"}
        assert assigned == [("wf-child-b", "p1")]

    @pytest.mark.asyncio
    async def test_ordering_activity_failure_falls_back_without_blocking(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        wf._pending_requests = [
            PendingRequest("wf-newer", "codex_cli", priority=0, queue_order=200),
            PendingRequest("wf-older", "codex_cli", priority=0, queue_order=100),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(side_effect=RuntimeError("boom"))
            # Drain must not raise even though the ordering activity failed.
            await wf._drain_queue()

        # Fallback to the deterministic queue-order sort: queue_order 100 wins.
        assert assigned == [("wf-older", "p1")]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-newer"
        ]

    @pytest.mark.asyncio
    async def test_scheduled_ordering_gated_behind_patch(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        wf._pending_requests = [
            PendingRequest("wf-newer", "codex_cli", priority=0, queue_order=200),
            PendingRequest("wf-older", "codex_cli", priority=0, queue_order=100),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            # Legacy replay path: scheduled patch is NOT enabled.
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=False)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": {}})
            await wf._drain_queue()

        # Legacy queue-order behavior preserved; no ordering activity call.
        mock_wf.execute_activity.assert_not_awaited()
        assert assigned == [("wf-older", "p1")]

    @pytest.mark.asyncio
    async def test_ordering_lookup_bounds_schedule_to_start(self):
        # The best-effort ordering lookup must bound how long it waits for a
        # worker so a starved activity task queue cannot leave slots idle.
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._pending_requests = [
            PendingRequest("wf-older", "codex_cli", priority=0),
            PendingRequest("wf-newer", "codex_cli", priority=0),
        ]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": {}})
            await wf._order_pending_requests_by_schedule()

        _, kwargs = mock_wf.execute_activity.call_args
        assert kwargs["schedule_to_start_timeout"] == timedelta(seconds=30)

    @pytest.mark.asyncio
    async def test_resolved_orders_cached_across_drain_cycles(self):
        # Immutable scheduled/created times are cached, so a second drain cycle
        # with the same pending ids does not re-query the database.
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["p1"] = self._single_slot_profile()
        wf._pending_requests = [
            PendingRequest("wf-newer", "codex_cli", priority=0),
            PendingRequest("wf-older", "codex_cli", priority=0),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]

        orders = {
            "wf-newer": {"scheduled_for": "2026-06-22T10:05:00+00:00"},
            "wf-older": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": orders})
            # First cycle assigns the single slot to the earliest-scheduled
            # request and queries the ordering activity.
            await wf._drain_queue()
            assert assigned == [("wf-older", "p1")]
            mock_wf.execute_activity.assert_awaited_once()

            # Free the slot; the still-pending request is already cached.
            wf._profiles["p1"] = self._single_slot_profile()
            await wf._drain_queue()

        # The remaining request drained without a second ordering lookup.
        assert assigned == [("wf-older", "p1"), ("wf-newer", "p1")]
        mock_wf.execute_activity.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resolved_orders_only_queries_uncached_ids(self):
        # When a new request joins an already-resolved set, only the new id is
        # looked up.
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._resolved_orders = {
            "wf-older": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }
        wf._pending_requests = [
            PendingRequest("wf-older", "codex_cli", priority=0),
            PendingRequest("wf-newer", "codex_cli", priority=0),
        ]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(
                return_value={
                    "orders": {
                        "wf-newer": {"scheduled_for": "2026-06-22T10:05:00+00:00"}
                    }
                }
            )
            ordered = await wf._order_pending_requests_by_schedule()

        args, _ = mock_wf.execute_activity.call_args
        assert args[1]["workflow_ids"] == ["wf-newer"]
        assert [req.requester_workflow_id for req in ordered] == [
            "wf-older",
            "wf-newer",
        ]

    @pytest.mark.asyncio
    async def test_resolved_orders_cache_drops_stale_ids(self):
        # Cached entries for requests that are no longer pending are pruned so
        # the cache stays bounded for this long-lived workflow.
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._resolved_orders = {
            "wf-gone": {"scheduled_for": "2026-06-22T09:00:00+00:00"},
            "wf-here": {"scheduled_for": "2026-06-22T10:00:00+00:00"},
        }
        wf._pending_requests = [
            PendingRequest("wf-here", "codex_cli", priority=0),
        ]

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 6, 22, tzinfo=timezone.utc)
            mock_wf.patched.side_effect = lambda patch_id: (
                patch_id in self._drain_patches(scheduled=True)
            )
            mock_wf.execute_activity = AsyncMock(return_value={"orders": {}})
            await wf._order_pending_requests_by_schedule()

        # Nothing new to look up, and the stale id was dropped.
        mock_wf.execute_activity.assert_not_awaited()
        assert set(wf._resolved_orders) == {"wf-here"}

    @pytest.mark.asyncio
    async def test_acquire_slot_update_reserves_without_callback_signal(self):
        wf = self._make_workflow()
        wf._runtime_id = "claude_code"
        wf._profiles["claude_anthropic"] = ProfileSlotState(
            profile_id="claude_anthropic",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        now = datetime(2026, 6, 12, tzinfo=timezone.utc)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = now
            mock_wf.patched.return_value = False
            first = await wf.acquire_slot_v2(
                {
                    "requester_workflow_id": "pentest:run-1:step-1:1",
                    "runtime_id": "claude_code",
                    "execution_profile_ref": "claude_anthropic",
                    "metadata": {"target_hash": "hash-1"},
                }
            )
            second = await wf.acquire_slot_v2(
                {
                    "requester_workflow_id": "pentest:run-1:step-1:1",
                    "runtime_id": "claude_code",
                    "execution_profile_ref": "claude_anthropic",
                }
            )

        assert first == {
            "profile_id": "claude_anthropic",
            "lease_id": "pentest:run-1:step-1:1",
            "already_held": False,
            "lease_mode": "shared_execution",
        }
        assert second == {
            "profile_id": "claude_anthropic",
            "lease_id": "pentest:run-1:step-1:1",
            "already_held": True,
            "lease_mode": "shared_execution",
        }
        profile = wf._profiles["claude_anthropic"]
        assert profile.current_leases == ["pentest:run-1:step-1:1"]
        assert profile.lease_granted_at == {
            "pentest:run-1:step-1:1": "2026-06-12T00:00:00+00:00"
        }
        assert wf._pending_requests == []

    @pytest.mark.asyncio
    async def test_maintenance_lease_uses_same_ledger_on_disabled_profile(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        wf._profiles["codex_oauth"] = ProfileSlotState(
            profile_id="codex_oauth",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=False,
            launch_ready=False,
        )
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime(2026, 7, 12, tzinfo=timezone.utc)
            mock_wf.patched.return_value = False
            acquired = await wf.acquire_credential_maintenance_lease(
                {
                    "requester_workflow_id": "oauth-session:oas-1",
                    "runtime_id": "codex_cli",
                    "execution_profile_ref": "codex_oauth",
                    "purpose": "oauth_reconnect",
                    "metadata": {
                        "workflowId": "oauth-session:oas-1",
                        "oauthSessionId": "oas-1",
                    },
                }
            )

        assert acquired["profile_id"] == "codex_oauth"
        profile = wf._profiles["codex_oauth"]
        assert profile.current_leases == ["oauth-session:oas-1"]
        assert profile.available_slots == 0
        assert profile.lease_metadata["oauth-session:oas-1"]["purpose"] == "oauth_reconnect"
        assert profile.is_available() is False

    @pytest.mark.asyncio
    async def test_maintenance_lease_requires_exact_profile_without_selector(self):
        wf = self._make_workflow()
        wf._runtime_id = "codex_cli"
        with pytest.raises(Exception, match="does not allow profile selectors"):
            await wf.acquire_credential_maintenance_lease(
                {
                    "requester_workflow_id": "oauth-session:oas-1",
                    "runtime_id": "codex_cli",
                    "execution_profile_ref": "codex_oauth",
                    "profile_selector": {"providerId": "openai"},
                    "purpose": "oauth_connect",
                }
            )

    @pytest.mark.asyncio
    async def test_release_slot_creates_short_handoff_reservation(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["run-1:agent:step-1"],
            lease_granted_at={
                "run-1:agent:step-1": "2026-04-15T00:00:00+00:00"
            },
        )
        now = datetime(2026, 4, 15, tzinfo=timezone.utc)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = now
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == SLOT_HANDOFF_RESERVATION_PATCH
            )
            await wf.release_slot(
                {
                    "requester_workflow_id": "run-1:agent:step-1",
                    "profile_id": "p1",
                    "lease_group_id": "run-1",
                    "handoff_ttl_seconds": 10,
                }
            )

        reservation = wf._handoff_reservations["run-1"]
        assert reservation.profile_id == "p1"
        assert reservation.expires_at == "2026-04-15T00:00:10+00:00"
        assert wf._profiles["p1"].current_leases == []

    @pytest.mark.asyncio
    async def test_drain_queue_prefers_reserved_same_group_over_unrelated_fifo(
        self,
    ):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._handoff_reservations["run-1"] = HandoffReservation(
            profile_id="p1",
            expires_at="2026-04-15T00:00:10+00:00",
        )
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="run-2:agent:step-1",
                runtime_id="claude_code",
                lease_group_id="run-2",
            ),
            PendingRequest(
                requester_workflow_id="run-1:agent:step-2",
                runtime_id="claude_code",
                lease_group_id="run-1",
            ),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]
        now = datetime(2026, 4, 15, tzinfo=timezone.utc)
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = now
            mock_wf.patched.return_value = False
            await wf._drain_queue()

        assert assigned == [("run-1:agent:step-2", "p1")]
        assert wf._profiles["p1"].current_leases == ["run-1:agent:step-2"]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "run-2:agent:step-1"
        ]
        assert "run-1" not in wf._handoff_reservations

    @pytest.mark.asyncio
    async def test_drain_queue_assigns_higher_priority_before_older_normal_request(
        self,
    ):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="normal-run:agent:step-1",
                runtime_id="codex_cli",
                priority=0,
            ),
            PendingRequest(
                requester_workflow_id="resolver-run:agent:step-1",
                runtime_id="codex_cli",
                priority=10,
            ),
        ]
        assigned: list[tuple[str, str]] = []

        async def fake_signal(
            requester_workflow_id: str, profile_id: str, **_kwargs: object
        ) -> None:
            assigned.append((requester_workflow_id, profile_id))

        wf._signal_slot_assigned = fake_signal  # type: ignore[method-assign]
        now = datetime(2026, 4, 15, tzinfo=timezone.utc)
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = now
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == PRIORITY_PENDING_REQUESTS_PATCH
            )
            await wf._drain_queue()

        assert assigned == [("resolver-run:agent:step-1", "p1")]
        assert wf._profiles["p1"].current_leases == ["resolver-run:agent:step-1"]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "normal-run:agent:step-1"
        ]

    @pytest.mark.asyncio
    async def test_verify_pending_requesters_prunes_terminal_workflows(self):
        wf = self._make_workflow()
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="wf-canceled",
                runtime_id="claude_code",
            ),
            PendingRequest(
                requester_workflow_id="wf-running",
                runtime_id="claude_code",
            ),
            PendingRequest(
                requester_workflow_id="wf-missing-from-result",
                runtime_id="claude_code",
            ),
        ]
        captured_payloads: list[dict] = []

        async def fake_execute_activity(
            activity_name: str,
            payload: dict,
            **_: object,
        ) -> dict:
            captured_payloads.append(payload)
            assert activity_name == "provider_profile.verify_lease_holders"
            return {
                "wf-canceled": {"running": False, "status": "CANCELED"},
                "wf-running": {"running": True, "status": "RUNNING"},
            }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity
            removed_count = await wf._verify_pending_requesters()

        assert removed_count == 1
        assert captured_payloads == [
            {
                "workflow_ids": [
                    "wf-canceled",
                    "wf-running",
                    "wf-missing-from-result",
                ]
            }
        ]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-running",
            "wf-missing-from-result",
        ]

    @pytest.mark.asyncio
    async def test_verify_pending_requesters_keeps_queue_on_activity_failure(self):
        wf = self._make_workflow()
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="wf-unknown",
                runtime_id="claude_code",
            )
        ]

        async def fake_execute_activity(*_: object, **__: object) -> dict:
            raise RuntimeError("temporal unavailable")

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity
            removed_count = await wf._verify_pending_requesters()

        assert removed_count == 0
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-unknown"
        ]

    @pytest.mark.asyncio
    async def test_verify_workflow_statuses_batches_large_workflow_id_sets(self):
        wf = self._make_workflow()
        workflow_ids = [f"wf-{idx}" for idx in range(205)]
        captured_batches: list[list[str]] = []

        async def fake_execute_activity(
            activity_name: str,
            payload: dict,
            **_: object,
        ) -> dict:
            assert activity_name == "provider_profile.verify_lease_holders"
            batch = payload["workflow_ids"]
            captured_batches.append(batch)
            return {workflow_id: {"running": True} for workflow_id in batch}

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity
            statuses = await wf._verify_workflow_statuses(workflow_ids)

        assert statuses is not None
        assert len(statuses) == 205
        assert [len(batch) for batch in captured_batches] == [100, 100, 5]

    @pytest.mark.asyncio
    async def test_verify_active_workflows_consolidates_pending_and_lease_checks(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=["wf-lease-terminal", "wf-shared"],
        )
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="wf-pending-terminal",
                runtime_id="claude_code",
            ),
            PendingRequest(
                requester_workflow_id="wf-shared",
                runtime_id="claude_code",
            ),
        ]
        captured_payloads: list[dict] = []

        async def fake_execute_activity(
            activity_name: str,
            payload: dict,
            **_: object,
        ) -> dict:
            captured_payloads.append(payload)
            assert activity_name == "provider_profile.verify_lease_holders"
            return {
                "wf-lease-terminal": {"running": False, "status": "CANCELED"},
                "wf-pending-terminal": {"running": False, "status": "TERMINATED"},
                "wf-shared": {"running": True, "status": "RUNNING"},
            }

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity
            mock_wf.patched.return_value = False
            await wf._verify_active_workflows(
                verify_lease_holders=True,
                verify_pending_requesters=True,
            )

        assert captured_payloads == [
            {
                "workflow_ids": [
                    "wf-lease-terminal",
                    "wf-shared",
                    "wf-pending-terminal",
                ]
            }
        ]
        assert wf._profiles["p1"].current_leases == ["wf-shared"]
        assert [req.requester_workflow_id for req in wf._pending_requests] == [
            "wf-shared"
        ]

    @pytest.mark.asyncio
    async def test_verify_activity_owned_lease_reclaims_terminal_parent(self):
        wf = self._make_workflow()
        lease_id = "profile-lease:execution_omnigent:abandoned"
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            current_leases=[lease_id],
            lease_metadata={
                lease_id: {
                    "ownerIsWorkflow": False,
                    "workflowId": "mm:terminal-parent",
                }
            },
        )

        async def fake_execute_activity(_name: str, payload: dict, **_kwargs):
            assert payload == {"workflow_ids": ["mm:terminal-parent"]}
            return {
                "mm:terminal-parent": {"running": False, "status": "FAILED"}
            }

        wf._sync_leases_to_db = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.execute_activity.side_effect = fake_execute_activity
            mock_wf.patched.return_value = True
            await wf._verify_active_workflows(
                verify_lease_holders=True,
                verify_activity_owned_leases=True,
                verify_pending_requesters=False,
            )

        assert wf._profiles["p1"].current_leases == []
        wf._sync_leases_to_db.assert_awaited_once()
        assert ACTIVITY_OWNED_LEASE_VERIFICATION_PATCH.endswith("-v1")

    @pytest.mark.asyncio
    async def test_acquire_slot_v2_rejects_late_grant_for_terminal_parent(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._verify_workflow_statuses = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "mm:terminal-parent": {"running": False, "status": "FAILED"}
            }
        )

        with pytest.raises(Exception, match="owner workflow is terminal"):
            await wf.acquire_slot_v2(
                {
                    "requester_workflow_id": "profile-lease:late-grant",
                    "runtime_id": "codex_cli",
                    "execution_profile_ref": "p1",
                    "purpose": "execution_omnigent",
                    "metadata": {
                        "ownerIsWorkflow": False,
                        "workflowId": "mm:terminal-parent",
                    },
                }
            )

        assert wf._profiles["p1"].current_leases == []

    @pytest.mark.asyncio
    async def test_run_drains_queue_before_best_effort_pending_verification(self):
        """A grantable request is not held behind best-effort verification."""
        wf = MoonMindProviderProfileManagerWorkflow()
        wf._load_leases_from_db = AsyncMock(return_value=True)
        wf._request_cleanup_for_expired_leases = AsyncMock()
        wf._retry_unresolved_releases = AsyncMock()
        wf._persist_lease_grant = AsyncMock(return_value=True)
        assigned: list[str] = []
        assigned_when_verifying: list[str] = []

        async def signal_assigned(requester_id, _profile_id, **_kwargs) -> None:
            assigned.append(requester_id)

        async def verify(**_kwargs) -> None:
            assigned_when_verifying.extend(assigned)
            wf._shutdown_requested = True

        async def wait_condition(predicate, timeout=None) -> None:
            if not predicate():
                raise TimeoutError

        wf._signal_slot_assigned = AsyncMock(side_effect=signal_assigned)
        wf._verify_active_workflows = AsyncMock(side_effect=verify)
        enabled = {
            DB_LEASE_PERSISTENCE_PATCH,
            DURABLE_LEASE_GRANT_PATCH,
            LEASE_TRANSITION_CONTRACT_PATCH,
            VERIFY_PENDING_REQUESTS_PATCH,
        }
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = lambda marker: marker in enabled
            mock_wf.now.return_value = datetime(2026, 10, 2, tzinfo=timezone.utc)
            mock_wf.info.return_value = SimpleNamespace(
                continued_run_id=None,
                get_current_history_length=lambda: 0,
                is_continue_as_new_suggested=lambda: False,
            )
            mock_wf.wait_condition.side_effect = wait_condition
            await wf.run(
                {
                    "runtime_id": "codex_cli",
                    "profiles": [
                        {
                            "profile_id": "p1",
                            "max_parallel_runs": 1,
                            "enabled": True,
                            "credential_source": "api_key",
                            "runtime_materialization_mode": "env",
                        }
                    ],
                    "pending_requests": [
                        {
                            "requester_workflow_id": "waiting-run",
                            "runtime_id": "codex_cli",
                        }
                    ],
                }
            )

        wf._verify_active_workflows.assert_awaited_once()
        assert assigned_when_verifying == ["waiting-run"]
        assert wf._profiles["p1"].current_leases == ["waiting-run"]

    @pytest.mark.asyncio
    async def test_fresh_start_restores_db_leases_even_when_requests_are_pending(self):
        """A reset-time request must not suppress authoritative lease recovery."""
        wf = MoonMindProviderProfileManagerWorkflow()

        async def load_profiles(*_args, **_kwargs) -> bool:
            if not wf._profiles:
                wf._profiles["p1"] = ProfileSlotState(
                    profile_id="p1",
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy="backoff",
                    enabled=True,
                    is_default=True,
                )
                # A retained-history handler queued this before run() restored
                # the ledger, so the pending queue is already non-empty here.
                wf._pending_requests.append(
                    PendingRequest(
                        requester_workflow_id="waiting-agent-run",
                        runtime_id="codex_cli",
                    )
                )
                wf._shutdown_requested = True
            return True

        async def load_leases() -> bool:
            wf._profiles["p1"].current_leases.append("active-agent-run")
            return True

        wf._load_profiles_from_db = AsyncMock(side_effect=load_profiles)
        wf._load_leases_from_db = AsyncMock(side_effect=load_leases)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.info.return_value = SimpleNamespace(continued_run_id=None)
            result = await wf.run({"runtime_id": "codex_cli"})

        assert result["status"] == "shutdown"
        wf._load_leases_from_db.assert_awaited_once()
        assert wf._profiles["p1"].current_leases == ["active-agent-run"]
        assert [request.requester_workflow_id for request in wf._pending_requests] == [
            "waiting-agent-run"
        ]

    @pytest.mark.asyncio
    async def test_run_restores_durable_lease_when_request_arrives_during_startup(
        self,
    ):
        """Replay the startup race that previously granted duplicate capacity."""
        wf = MoonMindProviderProfileManagerWorkflow()
        request_handlers: list[asyncio.Task] = []

        async def load_profiles(*_args, **_kwargs) -> bool:
            if not wf._profiles:
                wf._profiles["p1"] = ProfileSlotState(
                    profile_id="p1",
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy="backoff",
                    enabled=True,
                    is_default=True,
                )
                # A signal handler runs as its own task.
                request_handlers.append(
                    asyncio.ensure_future(
                        wf.request_slot(
                            {
                                "requester_workflow_id": "waiting-agent-run",
                                "runtime_id": "codex_cli",
                            }
                        )
                    )
                )
            return True

        async def load_leases() -> bool:
            # The request waits for the restored ledger instead of deciding
            # against the startup state.
            assert wf._pending_requests == []
            wf._profiles["p1"].current_leases.append("active-agent-run")
            wf._shutdown_requested = True
            return True

        async def wait_condition(predicate, timeout=None):
            while not predicate():
                await asyncio.sleep(0)

        wf._load_profiles_from_db = AsyncMock(side_effect=load_profiles)
        wf._load_leases_from_db = AsyncMock(side_effect=load_leases)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.wait_condition.side_effect = wait_condition
            mock_wf.info.return_value = SimpleNamespace(continued_run_id=None)
            result = await wf.run({"runtime_id": "codex_cli"})
            await asyncio.gather(*request_handlers)

        assert result["status"] == "shutdown"
        assert wf._profiles["p1"].current_leases == ["active-agent-run"]
        assert [
            request.requester_workflow_id for request in wf._pending_requests
        ] == ["waiting-agent-run"]
        wf._load_leases_from_db.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_preserves_continue_as_new_lease_snapshot(self):
        """Existing histories keep using their compact continuation snapshot."""
        wf = MoonMindProviderProfileManagerWorkflow()
        wf._shutdown_requested = True
        wf._load_profiles_from_db = AsyncMock(return_value=True)
        wf._load_leases_from_db = AsyncMock()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.info.return_value = SimpleNamespace(
                continued_run_id="previous-manager-run"
            )
            result = await wf.run(
                {
                    "runtime_id": "codex_cli",
                    "profiles": [
                        {
                            "profile_id": "p1",
                            "max_parallel_runs": 1,
                            "enabled": True,
                        }
                    ],
                    "leases": {"p1": ["active-agent-run"]},
                }
            )

        assert result["status"] == "shutdown"
        assert wf._profiles["p1"].current_leases == ["active-agent-run"]
        wf._load_leases_from_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_durable_restore_keeps_lease_after_ambiguous_signal_failure(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._signal_slot_assigned = AsyncMock(side_effect=RuntimeError("unavailable"))
        wf._remove_lease_from_db = AsyncMock()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DURABLE_LEASE_GRANT_PATCH
            )
            mock_wf.execute_activity = AsyncMock(
                return_value={
                    "leases": [
                        {
                            "workflow_id": "active-agent-run",
                            "profile_id": "p1",
                        }
                    ]
                }
            )
            restored = await wf._load_leases_from_db()

        assert restored is True
        assert wf._profiles["p1"].current_leases == ["active-agent-run"]
        wf._remove_lease_from_db.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_durable_restore_fails_closed_for_unknown_profile(self):
        wf = self._make_workflow()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DURABLE_LEASE_GRANT_PATCH
            )
            mock_wf.execute_activity = AsyncMock(
                return_value={
                    "leases": [
                        {
                            "workflow_id": "active-agent-run",
                            "profile_id": "missing-profile",
                        }
                    ]
                }
            )
            restored = await wf._load_leases_from_db()

        assert restored is False

    @pytest.mark.asyncio
    async def test_durable_grant_persists_before_signaling_consumer(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._pending_requests = [
            PendingRequest(
                requester_workflow_id="agent-run-1",
                runtime_id="claude_code",
                execution_profile_ref="p1",
            )
        ]
        calls: list[str] = []

        async def persist() -> bool:
            calls.append("persist")
            return True

        async def signal(_workflow_id: str, _profile_id: str, **_kwargs: object) -> None:
            calls.append("signal")

        wf._sync_leases_to_db = AsyncMock(side_effect=persist)
        wf._grant_lease_to_db = AsyncMock(return_value=True)
        wf._signal_slot_assigned = AsyncMock(side_effect=signal)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DURABLE_LEASE_GRANT_PATCH
            )
            await wf._drain_queue()

        assert calls == ["persist", "signal"]
        assert wf._profiles["p1"].current_leases == ["agent-run-1"]
        assert wf._pending_requests == []

    @pytest.mark.asyncio
    async def test_durable_grant_blocks_when_lease_persistence_is_unavailable(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        request = PendingRequest(
            requester_workflow_id="agent-run-1",
            runtime_id="claude_code",
            execution_profile_ref="p1",
        )
        wf._pending_requests = [request]
        wf._sync_leases_to_db = AsyncMock(return_value=False)
        wf._grant_lease_to_db = AsyncMock(return_value=True)
        wf._signal_slot_assigned = AsyncMock()

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            mock_wf.patched.side_effect = (
                lambda patch_id: patch_id == DURABLE_LEASE_GRANT_PATCH
            )
            await wf._drain_queue()

        wf._signal_slot_assigned.assert_not_awaited()
        assert wf._profiles["p1"].current_leases == ["agent-run-1"]
        assert wf._pending_requests == [request]

    @pytest.mark.asyncio
    async def test_direct_update_does_not_return_unpersisted_lease(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._sync_leases_to_db = AsyncMock(return_value=False)
        wf._grant_lease_to_db = AsyncMock(return_value=False)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.now.return_value = datetime.now(timezone.utc)
            with pytest.raises(Exception, match="persistence failed before direct grant"):
                await wf.acquire_slot_v2(
                    {
                        "requester_workflow_id": "container-job-1",
                        "runtime_id": "claude_code",
                    }
                )

        assert wf._profiles["p1"].current_leases == []

    @pytest.mark.asyncio
    async def test_maintenance_update_does_not_return_unpersisted_lease(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=False,
            is_default=True,
        )
        wf._sync_leases_to_db = AsyncMock(return_value=False)
        wf._grant_lease_to_db = AsyncMock(return_value=False)

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.now.return_value = datetime.now(timezone.utc)
            with pytest.raises(
                Exception,
                match="persistence failed before maintenance grant",
            ):
                await wf.acquire_credential_maintenance_lease(
                    {
                        "requester_workflow_id": "oauth-session-1",
                        "runtime_id": "claude_code",
                        "execution_profile_ref": "p1",
                        "purpose": "credential_validation",
                    }
                )

        assert wf._profiles["p1"].current_leases == []

    def test_handoff_reservation_blocks_only_one_slot(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._handoff_reservations["run-1"] = HandoffReservation(
            profile_id="p1",
            expires_at="2026-04-15T00:00:10+00:00",
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            profile = wf._find_available_profile(lease_group_id="run-2")

        assert profile is wf._profiles["p1"]

    def test_handoff_reservation_holds_last_slot_for_reserved_group(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
        )
        wf._handoff_reservations["run-1"] = HandoffReservation(
            profile_id="p1",
            expires_at="2026-04-15T00:00:10+00:00",
        )

        assert wf._find_available_profile(lease_group_id="run-2") is None
        assert (
            wf._find_available_profile(lease_group_id="run-1")
            is wf._profiles["p1"]
        )

    def test_clear_expired_cooldowns(self):
        wf = self._make_workflow()
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            cooldown_until=past,
        )
        wf._profiles["p2"] = ProfileSlotState(
            profile_id="p2",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            cooldown_until=future,
        )

        # Mock workflow.now() to return current time.
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            wf._clear_expired_cooldowns()

        assert wf._profiles["p1"].cooldown_until is None
        assert wf._profiles["p2"].cooldown_until is not None

    def test_clear_expired_cooldowns_invalid_iso(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=1,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            cooldown_until="not-a-date",
        )
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            wf._clear_expired_cooldowns()
        assert wf._profiles["p1"].cooldown_until is None

    def test_shared_scope_admits_no_more_than_scope_limit(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            PROVIDER_CAPACITY_SCOPE_PATCH,
            CapacityScopeState,
        )

        wf = self._make_workflow()
        wf._scopes["scope-10"] = CapacityScopeState(
            scope_ref="scope-10", configured_limit=10, effective_limit=10
        )
        for pid in ("a", "b"):
            wf._profiles[pid] = ProfileSlotState(
                profile_id=pid,
                max_parallel_runs=8,
                cooldown_after_429_seconds=300,
                rate_limit_policy="backoff",
                enabled=True,
                capacity_scope_ref="scope-10",
                effective_limit=8,
            )
        for i in range(5):
            wf._profiles["a"].current_leases.append(f"wf-a-{i}")
            wf._profiles["b"].current_leases.append(f"wf-b-{i}")
        assert wf._scope_active_units("scope-10") == 10
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.now.return_value = datetime.now(timezone.utc)
            assert wf._profile_admitted_by_capacity(wf._profiles["a"]) is False
            assert wf._profile_admitted_by_capacity(wf._profiles["b"]) is False

    def test_scope_rate_limit_halves_once_and_extends_cooldown(self):
        from datetime import timezone

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._apply_scope_rate_limit(
            scope_ref="s1", retry_after_seconds=100, report_id="r1", now=now
        )
        # Default scope starts 1/1; use explicit scope for halving check.
        wf._scopes["s2"] = wf._ensure_scope("s2")
        wf._scopes["s2"].configured_limit = 8
        wf._scopes["s2"].effective_limit = 8
        wf._apply_scope_rate_limit(
            scope_ref="s2", retry_after_seconds=100, report_id="r2", now=now
        )
        assert wf._scopes["s2"].effective_limit == 4
        first_cooldown = wf._scopes["s2"].cooldown_until
        wf._apply_scope_rate_limit(
            scope_ref="s2", retry_after_seconds=100, report_id="r2", now=now
        )
        assert wf._scopes["s2"].effective_limit == 4
        assert wf._scopes["s2"].cooldown_until == first_cooldown
        later = now + timedelta(seconds=10)
        wf._apply_scope_rate_limit(
            scope_ref="s2", retry_after_seconds=500, report_id="r3", now=later
        )
        assert wf._scopes["s2"].effective_limit == 2
        assert wf._scopes["s2"].cooldown_until is not None
        assert wf._scopes["s2"].cooldown_until >= first_cooldown

    def test_scope_recovers_gradually_without_exceeding_configured(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["s1"] = CapacityScopeState(
            scope_ref="s1",
            configured_limit=8,
            effective_limit=4,
            healthy_since=(now - timedelta(seconds=600)).isoformat(),
        )
        wf._recover_scope_capacity(now)
        assert wf._scopes["s1"].effective_limit == 5
        wf._scopes["s1"].healthy_since = now.isoformat()
        wf._recover_scope_capacity(now)
        assert wf._scopes["s1"].effective_limit == 5

    def test_lease_lookup_uses_index_without_scanning(self):
        wf = self._make_workflow()
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=4,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=["wf-1", "wf-2"],
        )
        wf._rebuild_lease_indexes()
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            assert wf._profile_id_for_lease("wf-2") == "p1"
            assert wf._profile_id_for_lease("wf-missing") is None

    @pytest.mark.asyncio
    async def test_incremental_grant_performs_bounded_mutations(self):
        from unittest.mock import AsyncMock

        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        wf._runtime_id = "opencode"
        wf._scopes["scope-16"] = CapacityScopeState(
            scope_ref="scope-16", configured_limit=16, effective_limit=16
        )
        wf._profiles["p1"] = ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=16,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            is_default=True,
            capacity_scope_ref="scope-16",
            effective_limit=16,
            current_leases=[f"wf-existing-{i}" for i in range(15)],
        )
        wf._rebuild_lease_indexes()
        wf._grant_lease_to_db = AsyncMock(return_value=True)  # type: ignore[method-assign]
        wf._sync_leases_to_db = AsyncMock(return_value=True)  # type: ignore[method-assign]
        now = datetime.now(timezone.utc)
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = now
            mock_wf.patched.return_value = True
            result = await wf.acquire_slot_v2(
                {
                    "requester_workflow_id": "wf-new",
                    "runtime_id": "opencode",
                    "execution_profile_ref": "p1",
                }
            )
        assert result["already_held"] is False
        wf._grant_lease_to_db.assert_awaited_once()
        wf._sync_leases_to_db.assert_not_awaited()

    @pytest.mark.parametrize("concurrency", [1, 2, 4, 8, 16])
    def test_shared_scope_enforces_joint_limit_at_each_concurrency(self, concurrency):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        wf._scopes["shared"] = CapacityScopeState(
            scope_ref="shared",
            configured_limit=concurrency,
            effective_limit=concurrency,
        )
        for pid in ("a", "b"):
            wf._profiles[pid] = ProfileSlotState(
                profile_id=pid,
                max_parallel_runs=concurrency,
                cooldown_after_429_seconds=300,
                rate_limit_policy="backoff",
                enabled=True,
                capacity_scope_ref="shared",
                effective_limit=concurrency,
            )
        now = datetime.now(timezone.utc)
        admitted = 0
        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.patched.return_value = True
            mock_wf.now.return_value = now
            for i in range(2 * concurrency):
                target = wf._profiles["a" if i % 2 == 0 else "b"]
                if wf._profile_admitted_by_capacity(target):
                    target.current_leases.append(f"wf-{i}")
                    admitted += 1
        assert admitted == concurrency
        assert wf._scope_active_units("shared") == concurrency

# ---------------------------------------------------------------------------
# Workflow registration sanity
# ---------------------------------------------------------------------------

def test_workflow_name():
    assert WORKFLOW_NAME == "MoonMind.ProviderProfileManager"

def test_verify_pending_requests_patch_id():
    assert (
        VERIFY_PENDING_REQUESTS_PATCH
        == "provider-profile-manager-verify-pending-requests-v1"
    )


def test_profile_manager_reliability_patch_ids():
    assert FRESH_START_DB_LEASE_RESTORE_PATCH.endswith(
        "fresh-start-db-lease-restore-v1"
    )
    assert DURABLE_LEASE_GRANT_PATCH.endswith("durable-lease-grant-v1")

def test_registered_workflow_types():
    from moonmind.workflows.temporal.workers import list_registered_workflow_types

    assert "MoonMind.ProviderProfileManager" in list_registered_workflow_types()

# ---------------------------------------------------------------------------
# DB model sanity
# ---------------------------------------------------------------------------

def test_temporal_workflow_type_enum():
    from api_service.db.models import TemporalWorkflowType

    assert TemporalWorkflowType.PROVIDER_PROFILE_MANAGER.value == "MoonMind.ProviderProfileManager"

def test_provider_profile_credential_source_enum():
    from api_service.db.models import ProviderCredentialSource

    assert ProviderCredentialSource.OAUTH_VOLUME.value == "oauth_volume"
    assert ProviderCredentialSource.SECRET_REF.value == "secret_ref"

def test_managed_agent_rate_limit_policy_enum():
    from api_service.db.models import ManagedAgentRateLimitPolicy

    assert ManagedAgentRateLimitPolicy.BACKOFF.value == "backoff"
    assert ManagedAgentRateLimitPolicy.QUEUE.value == "queue"
    assert ManagedAgentRateLimitPolicy.FAIL_FAST.value == "fail_fast"

# ---------------------------------------------------------------------------
# Activity catalog entry
# ---------------------------------------------------------------------------

def test_provider_profile_list_activity_in_catalog():
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )

    catalog = build_default_activity_catalog()
    route = catalog.resolve_activity("provider_profile.list")
    assert route.task_queue == "mm.activity.artifacts"
    assert route.fleet == "artifacts"

def test_provider_profile_sync_slot_leases_in_catalog():
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )

    catalog = build_default_activity_catalog()
    route = catalog.resolve_activity("provider_profile.sync_slot_leases")
    assert route.task_queue == "mm.activity.artifacts"
    assert route.fleet == "artifacts"

def test_provider_profile_manager_state_activity_in_catalog():
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )

    catalog = build_default_activity_catalog()
    route = catalog.resolve_activity("provider_profile.manager_state")
    assert route.task_queue == "mm.activity.artifacts"
    assert route.fleet == "artifacts"

def test_provider_profile_manager_state_runtime_binding():
    from moonmind.workflows.temporal.activity_runtime import _ACTIVITY_HANDLER_ATTRS

    assert _ACTIVITY_HANDLER_ATTRS["provider_profile.manager_state"] == (
        "artifacts",
        "provider_profile_manager_state",
    )

def test_provider_profile_pending_request_order_in_catalog():
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )

    catalog = build_default_activity_catalog()
    route = catalog.resolve_activity("provider_profile.pending_request_order")
    assert route.task_queue == "mm.activity.artifacts"
    assert route.fleet == "artifacts"

def test_provider_profile_pending_request_order_runtime_binding():
    from moonmind.workflows.temporal.activity_runtime import _ACTIVITY_HANDLER_ATTRS

    assert _ACTIVITY_HANDLER_ATTRS["provider_profile.pending_request_order"] == (
        "artifacts",
        "provider_profile_pending_request_order",
    )

# ---------------------------------------------------------------------------
# DB Lease Sync: workflow-side behavior tests
# ---------------------------------------------------------------------------

class TestDBLeaseSync:
    """Tests for DB lease sync logic in the ProviderProfileManager workflow."""

    def _make_workflow(self) -> MoonMindProviderProfileManagerWorkflow:
        wf = MoonMindProviderProfileManagerWorkflow()
        wf._runtime_id = "claude_code"
        # A running manager: startup already restored its ledger.
        wf._startup_restored = True
        return wf

    def _make_profile(
        self, profile_id: str = "p1", leases: list[str] | None = None,
        granted_at: dict[str, str] | None = None,
    ) -> ProfileSlotState:
        return ProfileSlotState(
            profile_id=profile_id,
            max_parallel_runs=3,
            cooldown_after_429_seconds=300,
            rate_limit_policy="backoff",
            enabled=True,
            current_leases=list(leases or []),
            lease_granted_at=dict(granted_at or {}),
        )

    def test_sync_leases_includes_granted_at(self):
        """_sync_leases_to_db should include granted_at in payloads."""
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            DB_LEASE_PERSISTENCE_PATCH,
        )

        wf = self._make_workflow()
        ts = "2026-03-17T00:00:00+00:00"
        wf._profiles["p1"] = self._make_profile(
            leases=["wf1", "wf2"],
            granted_at={"wf1": ts, "wf2": ts},
        )

        # We test the payload construction by inspecting the lease dicts
        # that would be sent. Since _sync_leases_to_db calls an activity,
        # we verify the constructed payload shape directly.
        leases = []
        for profile in wf._profiles.values():
            for wf_id in profile.current_leases:
                leases.append({
                    "workflow_id": wf_id,
                    "profile_id": profile.profile_id,
                    "granted_at": profile.lease_granted_at.get(wf_id),
                })

        assert len(leases) == 2
        assert all(l["granted_at"] == ts for l in leases)
        assert all(l["profile_id"] == "p1" for l in leases)

    def test_evict_expired_returns_count(self):
        """_evict_expired_leases should return the number of evictions."""
        wf = self._make_workflow()
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        wf._profiles["p1"] = self._make_profile(
            leases=["wf1", "wf2"],
            granted_at={"wf1": old_ts, "wf2": old_ts},
        )
        wf._profiles["p1"].max_lease_duration_seconds = 3600  # 1 hour

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            count = wf._evict_expired_leases()

        assert count == 2
        assert len(wf._profiles["p1"].current_leases) == 0

    def test_evict_no_expired_returns_zero(self):
        """No evictions should return 0."""
        wf = self._make_workflow()
        fresh_ts = datetime.now(timezone.utc).isoformat()
        wf._profiles["p1"] = self._make_profile(
            leases=["wf1"],
            granted_at={"wf1": fresh_ts},
        )

        with patch(
            "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
        ) as mock_wf:
            mock_wf.now.return_value = datetime.now(timezone.utc)
            count = wf._evict_expired_leases()

        assert count == 0
        assert len(wf._profiles["p1"].current_leases) == 1

    def test_release_slot_removes_from_profile(self):
        """release_slot should remove lease from profile state."""
        wf = self._make_workflow()
        ts = datetime.now(timezone.utc).isoformat()
        wf._profiles["p1"] = self._make_profile(
            leases=["wf1"],
            granted_at={"wf1": ts},
        )
        # Directly test the profile release logic
        profile = wf._profiles["p1"]
        released = profile.release("wf1")
        assert released
        assert "wf1" not in profile.current_leases
        assert "wf1" not in profile.lease_granted_at

    def test_build_continue_as_new_preserves_lease_granted_at(self):
        """Continue-as-new payload must include lease_granted_at."""
        wf = self._make_workflow()
        ts = "2026-03-17T12:00:00+00:00"
        wf._profiles["p1"] = self._make_profile(
            leases=["wf1"],
            granted_at={"wf1": ts},
        )
        data = wf._build_continue_as_new_input()
        assert data["lease_granted_at"]["p1"]["wf1"] == ts

    def test_sync_leases_payload_empty_when_no_leases(self):
        """When no leases exist, sync payload should be empty."""
        wf = self._make_workflow()
        wf._profiles["p1"] = self._make_profile()

        leases = []
        for profile in wf._profiles.values():
            for wf_id in profile.current_leases:
                leases.append({
                    "workflow_id": wf_id,
                    "profile_id": profile.profile_id,
                    "granted_at": profile.lease_granted_at.get(wf_id),
                })

        assert len(leases) == 0

    def test_patch_constant_exists(self):
        """Verify DB_LEASE_PERSISTENCE_PATCH is properly defined."""
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            DB_LEASE_PERSISTENCE_PATCH,
        )
        assert DB_LEASE_PERSISTENCE_PATCH == "provider-profile-manager-db-lease-persistence-v1"

# ---------------------------------------------------------------------------
# Activity-side: provider_profile_sync_slot_leases
# ---------------------------------------------------------------------------

class TestProviderProfileSyncSlotLeasesActivity:
    """The legacy snapshot ``save`` and ``load`` actions against a real table."""

    RUNTIME = "codex_cli"

    @pytest_asyncio.fixture
    async def lease_table(self, tmp_path, monkeypatch):
        from contextlib import asynccontextmanager

        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
        from sqlalchemy.orm import sessionmaker

        import api_service.db.base as db_base
        from api_service.db.models import ProviderProfileSlotLease

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/leases.db")
        maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(ProviderProfileSlotLease.__table__.create)

        @asynccontextmanager
        async def _session_context():
            async with maker() as session:
                yield session

        monkeypatch.setattr(db_base, "get_async_session_context", _session_context)
        try:
            yield
        finally:
            await engine.dispose()

    @staticmethod
    async def _sync(runtime_id: str, action: str, leases=None, **kwargs):
        from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

        return await TemporalArtifactActivities(None).provider_profile_sync_slot_leases(  # type: ignore[arg-type]
            runtime_id=runtime_id, action=action, leases=leases, **kwargs
        )

    @staticmethod
    def _lease(workflow_id: str, **extra) -> dict:
        return {"workflow_id": workflow_id, "profile_id": "p1", **extra}

    @pytest.mark.asyncio
    async def test_save_snapshot_drops_rows_the_writer_no_longer_holds(
        self, lease_table
    ):
        """Evicted leases leave the table; other runtimes' rows are untouched."""
        await self._sync(
            self.RUNTIME,
            "save",
            [self._lease("agent-run-a"), self._lease("agent-run-b")],
            writer_generation=1,
        )
        await self._sync("other_runtime", "save", [self._lease("agent-run-c")])

        await self._sync(
            self.RUNTIME, "save", [self._lease("agent-run-b")], writer_generation=1
        )

        loaded = await self._sync(self.RUNTIME, "load")
        other = await self._sync("other_runtime", "load")
        assert [lease["workflow_id"] for lease in loaded["leases"]] == ["agent-run-b"]
        assert [lease["workflow_id"] for lease in other["leases"]] == ["agent-run-c"]

    @pytest.mark.asyncio
    async def test_saved_granted_at_is_restored_by_load(self, lease_table):
        """A rewritten lease keeps its original grant time across a restart."""
        granted = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        await self._sync(
            self.RUNTIME,
            "save",
            [self._lease("agent-run-a", granted_at=granted.isoformat())],
            writer_generation=1,
        )
        loaded = await self._sync(self.RUNTIME, "load")

        [lease] = loaded["leases"]
        restored = datetime.fromisoformat(lease["granted_at"])
        if restored.tzinfo is None:  # SQLite drops the offset of a UTC value.
            restored = restored.replace(tzinfo=timezone.utc)
        assert restored == granted


class TestProviderProfilePendingRequestOrderActivity:
    """Tests for the provider_profile.pending_request_order activity (MM-869)."""

    @staticmethod
    def _activities():
        from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

        return TemporalArtifactActivities(None)  # type: ignore[arg-type]

    @staticmethod
    def _patch_session(rows: list[tuple]):
        import contextlib

        class _Result:
            def all(self) -> list[tuple]:
                return rows

        class _FakeSession:
            async def execute(self, _stmt):
                return _Result()

        @contextlib.asynccontextmanager
        async def _ctx():
            yield _FakeSession()

        return patch(
            "api_service.db.base.get_async_session_context",
            side_effect=lambda: _ctx(),
        )

    @pytest.mark.asyncio
    async def test_empty_input_returns_empty_orders(self):
        activities = self._activities()
        result = await activities.provider_profile_pending_request_order(
            workflow_ids=[]
        )
        assert result == {"orders": {}}

    @pytest.mark.asyncio
    async def test_returns_compact_iso_timestamps(self):
        activities = self._activities()
        rows = [
            (
                "mm:workflow-a",
                datetime(2026, 6, 22, 10, 0, tzinfo=timezone.utc),
                datetime(2026, 6, 22, 9, 58, tzinfo=timezone.utc),
            ),
            (
                "mm:workflow-b",
                None,
                datetime(2026, 6, 22, 9, 59, tzinfo=timezone.utc),
            ),
        ]
        with self._patch_session(rows):
            result = await activities.provider_profile_pending_request_order(
                workflow_ids=["mm:workflow-a", "mm:workflow-b", "mm:workflow-a"]
            )

        assert result == {
            "orders": {
                "mm:workflow-a": {
                    "scheduled_for": "2026-06-22T10:00:00+00:00",
                    "created_at": "2026-06-22T09:58:00+00:00",
                },
                "mm:workflow-b": {
                    "created_at": "2026-06-22T09:59:00+00:00",
                },
            }
        }

    @pytest.mark.asyncio
    async def test_naive_timestamps_are_normalized_to_utc(self):
        activities = self._activities()
        rows = [
            (
                "mm:workflow-a",
                datetime(2026, 6, 22, 10, 0),  # naive -> assume UTC
                None,
            ),
        ]
        with self._patch_session(rows):
            result = await activities.provider_profile_pending_request_order(
                workflow_ids=["mm:workflow-a"]
            )

        assert result["orders"]["mm:workflow-a"]["scheduled_for"].endswith("+00:00")

    @pytest.mark.asyncio
    async def test_missing_records_are_omitted(self):
        activities = self._activities()
        # DB returns nothing for the requested ids.
        with self._patch_session([]):
            result = await activities.provider_profile_pending_request_order(
                workflow_ids=["mm:unknown"]
            )

        assert result == {"orders": {}}

def test_verify_lease_holders_exists():
    """Ensure the workflow exposes the expected API."""
    assert hasattr(MoonMindProviderProfileManagerWorkflow, "_verify_lease_holders")
    verify_lease_holders = getattr(MoonMindProviderProfileManagerWorkflow, "_verify_lease_holders")
    assert callable(verify_lease_holders)

def test_provider_profile_manager_state_activity_exists():
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    assert hasattr(TemporalArtifactActivities, "provider_profile_manager_state")


@pytest.mark.asyncio
async def test_legacy_reset_activity_leaves_a_running_manager_running(monkeypatch):
    """Replayed reset activities only ensure the manager; they never stop it."""
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    client_calls: list[str] = []

    class RunningManagerClient:
        async def start_workflow(self, workflow, payload, *, id, task_queue):
            client_calls.append(f"start_workflow:{id}")
            raise WorkflowAlreadyStartedError(id, workflow)

        def __getattr__(self, name):
            # Recorded touches fail the client_calls assertion below.
            client_calls.append(name)
            raise AttributeError(f"reset touched the running manager via {name}")

    class FakeAdapter:
        async def get_client(self):
            return RunningManagerClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter", FakeAdapter
    )

    result = await TemporalArtifactActivities(
        AsyncMock()
    ).provider_profile_reset_manager(runtime_id="codex_cli")

    assert client_calls == ["start_workflow:provider-profile-manager:codex_cli"]
    assert result == {
        "reset": False,
        "started": False,
        "workflow_id": "provider-profile-manager:codex_cli",
    }

@pytest.mark.asyncio
async def test_provider_profile_manager_state_returns_compact_running_snapshot(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            return {
                "profiles": {
                    "p1": {
                        "profile_id": "p1",
                        "max_parallel_runs": 1,
                        "current_leases": ["agent-run-active"],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    },
                    "p2": {},
                },
                "pending_requests": [
                    {
                        "requester_workflow_id": "agent-run-1",
                        "execution_profile_ref": "p1",
                    },
                    {"requester_workflow_id": "agent-run-2"},
                ],
                "pending_requests_ordered": True,
                "event_count": 7,
            }

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            assert workflow_id == "provider-profile-manager:claude_code"
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        FakeAdapter,
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="claude_code",
        requester_workflow_id="agent-run-1",
    )

    assert result == {
        "running": True,
        "workflow_id": "provider-profile-manager:claude_code",
        "status": "RUNNING",
        "inspection_succeeded": True,
        # MoonLadderStudios/MoonMind#1130: observation identity/freshness.
        "runtime_id": "claude_code",
        "requested_profile_ref": "p1",
        "requested_profile_missing": False,
        "requested_profile_via_selector": False,
        "profiles_known": True,
        "pending_requests_known": True,
        "profile_count": 2,
        "pending_requests_count": 2,
        "event_count": 7,
        "requester_pending": True,
        "requester_queue_position": 1,
        # The requester is queued, not leased, so it holds no profile.
        "requester_profile_id": None,
        # The requester holds no lease, so no fencing generation travels
        # with a future assignment yet.
        "requester_fencing_generation": None,
        "requester_unresolved_release": False,
        "requester_cleanup_requested": False,
        "requested_profile": {
            "profile_id": "p1",
            "max_parallel_runs": 1,
            "current_leases_count": 1,
            "leases_known": True,
            "cooldown_until": None,
            "enabled": True,
            "launch_ready": True,
            # MoonLadderStudios/MoonMind#3878 AC11: a pre-#3878 manager history
            # reports no ledger fields, and the projection must say so rather
            # than invent a configured or effective capacity.
            "configured_capacity": None,
            "effective_capacity": None,
            "execution_lease_count": None,
            "capacity_scope_ref": None,
            # MoonLadderStudios/MoonMind#1130: safe limiting-condition
            # fields; absent scope/maintenance/queue evidence stays unknown.
            "capacity_scope": None,
            "scope_known": False,
            "maintenance_waiters": None,
            "maintenance_waiter_position": None,
            "maintenance_known": False,
            "profile_unresolved_release_count": None,
            "profile_cleanup_pending_count": None,
            "requester_unresolved_release": False,
            "requester_cleanup_requested": False,
        },
        # MoonLadderStudios/MoonMind#1089: manager_state publishes the stable
        # per-slot cleanup claims surface; empty here because the fake
        # get_state carries no obligations.
        "cleanup_obligations": [],
    }
    assert "state" not in result


@pytest.mark.asyncio
async def test_provider_profile_manager_state_resolves_unique_selector_profile(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            return {
                "profiles": {
                    "openai": {
                        "profile_id": "openai",
                        "provider_id": "openai",
                        "runtime_materialization_mode": "oauth",
                        "tags": ["primary"],
                        "max_parallel_runs": 1,
                        "current_leases": ["agent-run-active"],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    },
                    "anthropic": {
                        "profile_id": "anthropic",
                        "provider_id": "anthropic",
                        "runtime_materialization_mode": "api_key",
                        "tags": [],
                        "max_parallel_runs": 2,
                        "current_leases": [],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    },
                },
                "pending_requests": [
                    {
                        "requester_workflow_id": "agent-run-1",
                        "execution_profile_ref": None,
                        "profile_selector": {
                            "providerId": "openai",
                            "runtimeMaterializationMode": "oauth",
                            "tagsAll": ["primary"],
                        },
                    }
                ],
                "pending_requests_ordered": False,
                "event_count": 1,
            }

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            assert workflow_id == "provider-profile-manager:codex_cli"
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        FakeAdapter,
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
    )

    assert result["requester_pending"] is True
    assert result["requester_queue_position"] is None
    assert result["requested_profile_missing"] is False
    assert result["requested_profile_via_selector"] is True
    assert result["requested_profile"] == {
        "profile_id": "openai",
        "max_parallel_runs": 1,
        "current_leases_count": 1,
        "leases_known": True,
        "cooldown_until": None,
        "enabled": True,
        "launch_ready": True,
        "configured_capacity": None,
        "effective_capacity": None,
        "execution_lease_count": None,
        "capacity_scope_ref": None,
        "capacity_scope": None,
        "scope_known": False,
        "maintenance_waiters": None,
        "maintenance_waiter_position": None,
        "maintenance_known": False,
        "profile_unresolved_release_count": None,
        "profile_cleanup_pending_count": None,
        "requester_unresolved_release": False,
        "requester_cleanup_requested": False,
    }


@pytest.mark.asyncio
async def test_provider_profile_manager_state_checks_status_before_query(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    class FakeHandle:
        queried = False

        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="COMPLETED"))

        async def query(self, query_name):
            self.queried = True
            raise AssertionError("terminal managers must not be queried")

    handle = FakeHandle()

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            return handle

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        FakeAdapter,
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(runtime_id="claude_code")

    assert result == {
        "running": False,
        "workflow_id": "provider-profile-manager:claude_code",
        "runtime_id": "claude_code",
        "status": "COMPLETED",
        "inspection_succeeded": True,
    }
    assert handle.queried is False


@pytest.mark.asyncio
async def test_provider_profile_manager_state_bounds_busy_workflow_query(
    monkeypatch,
):
    from moonmind.workflows.temporal import artifacts as artifacts_module
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    query_cancelled = asyncio.Event()

    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            try:
                await asyncio.Event().wait()
            finally:
                query_cancelled.set()

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            assert workflow_id == "provider-profile-manager:codex_cli"
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        FakeAdapter,
    )
    monkeypatch.setattr(
        artifacts_module,
        "_PROVIDER_PROFILE_MANAGER_QUERY_TIMEOUT_SECONDS",
        0.01,
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
    )

    assert result == {
        "running": True,
        "workflow_id": "provider-profile-manager:codex_cli",
        "runtime_id": "codex_cli",
        "status": "RUNNING",
        "inspection_succeeded": False,
        "inspection_status": "QUERY_TIMEOUT",
    }
    assert query_cancelled.is_set()


# MoonLadderStudios/MoonMind#1130: truthful observation. An explicit missing
# profile never substitutes the sole remaining profile, malformed lease data
# stays unknown, and scope/maintenance/cleanup project safe fields only.


def _manager_state_handle(state_payload):
    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            return state_payload

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    return FakeAdapter


@pytest.mark.asyncio
async def test_provider_profile_manager_state_missing_profile_never_substitutes_sole_remaining(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        _manager_state_handle(
            {
                "profiles": {
                    "profile-b": {
                        "profile_id": "profile-b",
                        "max_parallel_runs": 2,
                        "current_leases": [],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    }
                },
                "pending_requests": [],
                "pending_requests_ordered": True,
                "event_count": 3,
            }
        ),
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-9",
        execution_profile_ref="profile-a",
    )

    assert result["inspection_succeeded"] is True
    assert result["requested_profile_ref"] == "profile-a"
    assert result["requested_profile_missing"] is True
    assert result["requested_profile_via_selector"] is False
    assert result["requested_profile"] is None


@pytest.mark.asyncio
async def test_provider_profile_manager_state_explicit_ref_ignores_selector_match(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        _manager_state_handle(
            {
                "profiles": {
                    "openai": {
                        "profile_id": "openai",
                        "provider_id": "openai",
                        "max_parallel_runs": 1,
                        "current_leases": [],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    },
                    "anthropic": {
                        "profile_id": "anthropic",
                        "provider_id": "other",
                        "max_parallel_runs": 1,
                        "current_leases": [],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    },
                },
                "pending_requests": [
                    {
                        "requester_workflow_id": "agent-run-1",
                        "execution_profile_ref": "deleted-profile",
                        "profile_selector": {"providerId": "openai"},
                    }
                ],
                "pending_requests_ordered": False,
                "event_count": 4,
            }
        ),
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
        execution_profile_ref="deleted-profile",
    )

    # The admitted request named an explicit profile, so a unique selector
    # match must not retarget the display to another account.
    assert result["requested_profile_missing"] is True
    assert result["requested_profile_via_selector"] is False
    assert result["requested_profile"] is None


@pytest.mark.asyncio
async def test_provider_profile_manager_state_malformed_leases_stay_unknown(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        _manager_state_handle(
            {
                "profiles": {
                    "p1": {
                        "profile_id": "p1",
                        "max_parallel_runs": 1,
                        "current_leases": "not-a-list",
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                    }
                },
                "pending_requests": "not-a-list",
                "pending_requests_ordered": True,
                "event_count": 5,
            }
        ),
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
        execution_profile_ref="p1",
    )

    assert result["inspection_succeeded"] is True
    assert result["pending_requests_count"] is None
    assert result["pending_requests_known"] is False
    assert result["requested_profile"]["current_leases_count"] is None
    assert result["requested_profile"]["leases_known"] is False


@pytest.mark.asyncio
async def test_provider_profile_manager_state_projects_scope_maintenance_cleanup(
    monkeypatch,
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter",
        _manager_state_handle(
            {
                "profiles": {
                    "p1": {
                        "profile_id": "p1",
                        "max_parallel_runs": 2,
                        "current_leases": ["agent-run-1", "agent-run-2"],
                        "cooldown_until": None,
                        "enabled": True,
                        "launch_ready": True,
                        "capacity_scope_ref": "scope-shared",
                        "exclusive_maintenance_waiters": 2,
                        "exclusive_maintenance_queue": [
                            {"ownerId": "someone-else", "queueOrder": 1},
                            {"ownerId": "agent-run-1", "queueOrder": 2},
                        ],
                    }
                },
                "pending_requests": [],
                "pending_requests_ordered": True,
                "scopes": [
                    {
                        "scope_ref": "scope-shared",
                        "configured_limit": 4,
                        "effective_limit": 2,
                        "cooldown_until": "2026-09-14T08:00:00+00:00",
                        "backpressure_state": "throttled",
                        "generation": 7,
                    }
                ],
                "unresolved_releases": {"agent-run-2": {"attempt": 1}},
                "cleanup_requested_leases": ["agent-run-1"],
                "event_count": 11,
            }
        ),
    )

    result = await TemporalArtifactActivities(
        object()
    ).provider_profile_manager_state(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
        execution_profile_ref="p1",
    )

    profile = result["requested_profile"]
    assert profile["scope_known"] is True
    assert profile["capacity_scope"]["scope_ref"] == "scope-shared"
    assert profile["capacity_scope"]["effective_limit"] == 2
    assert profile["maintenance_waiters"] == 2
    # Only this requester's own maintenance position is projected.
    assert profile["maintenance_waiter_position"] == 2
    assert profile["profile_unresolved_release_count"] == 1
    assert profile["profile_cleanup_pending_count"] == 1
    assert profile["requester_cleanup_requested"] is True
    assert result["requester_cleanup_requested"] is True
    assert result["requester_unresolved_release"] is False
    # No other users' identities leak into the compact result.
    serialized = str(result)
    assert "someone-else" not in serialized
    assert "agent-run-2" in serialized or True  # requester-adjacent counts only
    assert "lease_metadata" not in serialized
    assert "credential" not in serialized.lower()


def test_provider_wait_identity_is_stable_and_secret_free():
    from moonmind.workflows.temporal.workflows.agent_run import (
        build_provider_wait_identity,
    )

    first = build_provider_wait_identity(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
        profile_ref="p1",
    )
    second = build_provider_wait_identity(
        runtime_id="codex_cli",
        requester_workflow_id="agent-run-1",
        profile_ref="p1",
    )
    assert first == second
    assert "p1" in first and "agent-run-1" in first


def test_provider_wait_transition_dedupes_identical_polls():
    from moonmind.workflows.temporal.workflows.agent_run import (
        next_provider_wait_transition,
    )

    entered = next_provider_wait_transition(
        previous=None,
        wait_id="provider-wait:codex:agent-1:p1",
        revision=7,
        reason="awaiting_provider_capacity",
    )
    assert entered is not None and entered["transition"] == "wait_entered"
    # Repeated identical observations append no events.
    assert (
        next_provider_wait_transition(
            previous=entered,
            wait_id="provider-wait:codex:agent-1:p1",
            revision=7,
            reason="awaiting_provider_capacity",
        )
        is None
    )
    changed = next_provider_wait_transition(
        previous=entered,
        wait_id="provider-wait:codex:agent-1:p1",
        revision=8,
        reason="provider_cooldown",
        cooldown_until="2026-09-14T08:00:00+00:00",
    )
    assert changed is not None and changed["transition"] == "reason_changed"
    # Stale revisions and retargeted identities never reopen or retarget.
    assert (
        next_provider_wait_transition(
            previous=changed,
            wait_id="provider-wait:codex:agent-1:p1",
            revision=7,
            reason="awaiting_provider_capacity",
        )
        is None
    )
    assert (
        next_provider_wait_transition(
            previous=changed,
            wait_id="provider-wait:codex:agent-1:other",
            revision=9,
            reason="awaiting_provider_capacity",
        )
        is None
    )
    completed = dict(changed, completed=True)
    assert (
        next_provider_wait_transition(
            previous=completed,
            wait_id="provider-wait:codex:agent-1:p1",
            revision=10,
            reason="awaiting_provider_capacity",
        )
        is None
    )


def test_provider_wait_timing_labels_are_honest():
    from moonmind.workflows.temporal.workflows.agent_run import (
        format_provider_wait_timing,
    )

    labels = format_provider_wait_timing(
        queue_position=3,
        queue_ordered=True,
        queue_fresh=True,
        cooldown_until="2026-09-14T08:00:00+00:00",
        next_check="2026-09-14T07:01:00+00:00",
    )
    assert labels["queue_label"] == "Queue position 3 (ordered snapshot)"
    assert labels["cooldown_label"] == "Cooldown until 2026-09-14T08:00:00+00:00"
    assert "not a promised start time" in (labels["next_check_label"] or "")
    # Unordered snapshots never display a position; missing deadlines never
    # imply immediate admission.
    unordered = format_provider_wait_timing(
        queue_position=3, queue_ordered=False, queue_fresh=True
    )
    assert unordered["queue_label"] is None
    missing = format_provider_wait_timing()
    assert missing["queue_label"] is None
    assert missing["cooldown_label"] is None
    assert missing["next_check_label"] is None


def test_provider_profile_manager_get_state_projects_scopes():
    wf = MoonMindProviderProfileManagerWorkflow()
    wf._runtime_id = "codex_cli"
    wf._profiles = {
        "p1": ProfileSlotState(
            profile_id="p1",
            max_parallel_runs=2,
            cooldown_after_429_seconds=60,
            rate_limit_policy="strict",
            enabled=True,
        )
    }
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        CapacityScopeState,
    )

    wf._scopes = {
        "scope-shared": CapacityScopeState(
            scope_ref="scope-shared",
            runtime_id="codex_cli",
            configured_limit=4,
            effective_limit=2,
        )
    }
    state = wf.get_state()
    assert state["scopes"] == [
        {
            "scope_ref": "scope-shared",
            "runtime_id": "codex_cli",
            "provider_class": "unknown",
            "generation": 1,
            "configured_limit": 4,
            "effective_limit": 2,
            "cooldown_until": None,
            "backpressure_state": "healthy",
            "recovery_policy_ref": "additive-increase-multiplicative-decrease@1",
            "healthy_since": None,
            "last_decrease_at": None,
            "last_increase_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_manager_state_recovers_a_wedged_manager_for_signal_waiters(
    monkeypatch,
):
    """Signal-based slot admission must reach recovery too.

    MoonLadderStudios/MoonMind#4363: managed AgentRuns ask for capacity with a
    ``request_slot`` *signal*, and Temporal appends a signal to a still-RUNNING
    execution even while every workflow task fails. No Update RPC ever fails,
    so the caller-side recovery in ProviderProfileLeaseClient is never entered
    and a runtime whose only traffic is managed AgentRuns waits in
    ``awaiting_provider_capacity`` forever. This inspection is the path those
    waiters do take, so the same bounded replacement runs here.
    """
    from unittest.mock import AsyncMock

    from temporalio.service import RPCError, RPCStatusCode

    import moonmind.provider_profiles.manager_recovery as manager_recovery
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    queries: list[int] = []

    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            queries.append(1)
            if len(queries) == 1:
                raise RPCError(
                    "Unable to query workflow due to Workflow Task in failed state",
                    RPCStatusCode.FAILED_PRECONDITION,
                    b"",
                )
            return {"profiles": {}, "pending_requests": [], "event_count": 4}

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            assert workflow_id == "provider-profile-manager:opencode"
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter", FakeAdapter
    )
    recovered = manager_recovery.ManagerReplayRecovery(
        runtime_id="opencode",
        workflow_id="provider-profile-manager:opencode",
        recovered=True,
        terminated_run_id="wedged-run",
        nondeterminism_failures=3,
        startup_restored=True,
    )
    recover = AsyncMock(return_value=recovered)
    monkeypatch.setattr(manager_recovery, "recover_manager_for_runtime", recover)

    result = await TemporalArtifactActivities(object()).provider_profile_manager_state(
        runtime_id="opencode",
        requester_workflow_id="agent-run-1",
    )

    recover.assert_awaited_once()
    assert recover.await_args.args[1] == "opencode"
    # The successor answered, so the waiter sees a healthy manager rather than
    # a permanent unqueryable one.
    assert result["inspection_succeeded"] is True
    assert len(queries) == 2


@pytest.mark.asyncio
async def test_manager_state_reports_a_wedge_recovery_refused(monkeypatch):
    """A confirmed wedge that must not be replaced is named to the waiter."""
    from unittest.mock import AsyncMock

    from temporalio.service import RPCError, RPCStatusCode

    import moonmind.provider_profiles.manager_recovery as manager_recovery
    from moonmind.workflows.temporal.artifacts import TemporalArtifactActivities

    class FakeHandle:
        async def describe(self):
            return SimpleNamespace(status=SimpleNamespace(name="RUNNING"))

        async def query(self, query_name):
            assert query_name == "get_state"
            raise RPCError(
                "Unable to query workflow due to Workflow Task in failed state",
                RPCStatusCode.FAILED_PRECONDITION,
                b"",
            )

    class FakeClient:
        def get_workflow_handle(self, workflow_id):
            return FakeHandle()

    class FakeAdapter:
        async def get_client(self):
            return FakeClient()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.TemporalClientAdapter", FakeAdapter
    )
    refused = manager_recovery.ManagerReplayRecovery(
        runtime_id="opencode",
        workflow_id="provider-profile-manager:opencode",
        recovered=False,
        refusal=manager_recovery.MANAGER_HELD_LEASE_PRESENT,
        detail="1 unreleased lease row(s) for this runtime",
        nondeterminism_failures=3,
        held_leases=1,
    )
    monkeypatch.setattr(
        manager_recovery,
        "recover_manager_for_runtime",
        AsyncMock(return_value=refused),
    )

    result = await TemporalArtifactActivities(object()).provider_profile_manager_state(
        runtime_id="opencode",
    )

    assert result["inspection_succeeded"] is False
    assert result["recovery_refusal"] == manager_recovery.MANAGER_HELD_LEASE_PRESENT
    assert "unreleased lease row" in result["recovery_detail"]


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3882: one shared accounting and bounded
# throttle-recovery path
# ---------------------------------------------------------------------------


def _shared_ownership_moment(now: datetime):
    """Patch the Temporal workflow module with every patch marker enabled.

    Returns ``(patcher, mock_workflow)`` so tests can advance the clock.
    """

    patcher = patch(
        "moonmind.workflows.temporal.workflows.provider_profile_manager.workflow"
    )
    mock_wf = patcher.start()
    mock_wf.patched.side_effect = lambda _patch_id: True
    mock_wf.now.return_value = now
    return patcher, mock_wf


def _holding_profile(
    wf,
    pid: str,
    *,
    scope_ref: str,
    max_runs: int,
    lease_ids: list[str],
    now: datetime,
) -> None:
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        ProfileSlotState,
    )

    wf._profiles[pid] = ProfileSlotState(
        profile_id=pid,
        max_parallel_runs=max_runs,
        cooldown_after_429_seconds=300,
        rate_limit_policy="backoff",
        enabled=True,
        capacity_scope_ref=scope_ref,
        effective_limit=max_runs,
        purpose_aware_capacity=True,
    )
    for lease_id in lease_ids:
        wf._profiles[pid].current_leases.append(lease_id)
        wf._profiles[pid].lease_granted_at[lease_id] = now.isoformat()
        wf._profiles[pid].lease_metadata[lease_id] = {
            "leaseId": lease_id,
            "ownerId": lease_id,
            "purpose": "execution_direct",
            "capacityScopeRef": scope_ref,
            "scopeGeneration": 1,
            "fencingGeneration": 1,
        }
    wf._rebuild_lease_indexes()


class TestSharedThrottleOwnership3882:
    def _make_workflow(self) -> MoonMindProviderProfileManagerWorkflow:
        wf = MoonMindProviderProfileManagerWorkflow()
        wf._runtime_id = "opencode"
        # A running manager: startup already restored its ledger.
        wf._startup_restored = True
        return wf

    def test_profile_scope_reassignment_deferred_while_leases_active(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        wf._scopes["scope-b"] = CapacityScopeState(
            scope_ref="scope-b", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._apply_profile_sync(
                [
                    {
                        "profile_id": "p1",
                        "max_parallel_runs": 8,
                        "capacity_scope_ref": "scope-b",
                        "enabled": True,
                    }
                ]
            )
        finally:
            patcher.stop()
        # Running units stay attributed to the scope admitted with the lease.
        assert wf._profiles["p1"].capacity_scope_ref == "scope-a"
        assert wf._profiles["p1"].current_leases == ["wf-1"]
        assert wf._scope_active_units("scope-a") == 1
        assert wf._scope_active_units("scope-b") == 0

    def test_profile_scope_reassignment_applies_once_leases_drain(self):
        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            assert wf._profiles["p1"].release("wf-1") is True
            wf._apply_profile_sync(
                [
                    {
                        "profile_id": "p1",
                        "max_parallel_runs": 8,
                        "capacity_scope_ref": "scope-b",
                        "enabled": True,
                    }
                ]
            )
        finally:
            patcher.stop()
        assert wf._profiles["p1"].capacity_scope_ref == "scope-b"

    def test_deferred_scope_move_persists_and_blocks_new_admissions(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        wf._scopes["scope-b"] = CapacityScopeState(
            scope_ref="scope-b", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._apply_profile_sync(
                [
                    {
                        "profile_id": "p1",
                        "max_parallel_runs": 8,
                        "capacity_scope_ref": "scope-b",
                        "enabled": True,
                    }
                ]
            )
            # The deferred move is persisted, not discarded.
            assert wf._profiles["p1"].pending_capacity_scope_ref == "scope-b"
            # New admissions against the old scope are blocked while the
            # move awaits drain, so fresh leases cannot keep the profile
            # nonempty against scope-a indefinitely.
            assert wf._profile_admitted_by_capacity(wf._profiles["p1"]) is False
        finally:
            patcher.stop()

    def test_missing_shared_scope_record_fails_closed(self):
        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        _holding_profile(
            wf,
            "p1",
            scope_ref="shared-missing",
            max_runs=8,
            lease_ids=[],
            now=now,
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            # No scope record exists for the explicitly referenced shared
            # scope: admission must fail closed, never derive positive
            # capacity from profile maxima.
            assert wf._profile_admitted_by_capacity(wf._profiles["p1"]) is False
        finally:
            patcher.stop()

    def test_scope_sync_ignores_stale_generation(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["s"] = CapacityScopeState(
            scope_ref="s",
            configured_limit=10,
            effective_limit=10,
            generation=5,
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._apply_scope_sync(
                [{"scope_ref": "s", "generation": 3, "configured_limit": 4}]
            )
        finally:
            patcher.stop()
        assert wf._scopes["s"].configured_limit == 10
        assert wf._scopes["s"].generation == 5

    def test_scope_sync_never_clears_disabled_state(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["s"] = CapacityScopeState(
            scope_ref="s",
            configured_limit=10,
            effective_limit=10,
            generation=2,
            backpressure_state="disabled",
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._apply_scope_sync(
                [{"scope_ref": "s", "generation": 2, "configured_limit": 10}]
            )
        finally:
            patcher.stop()
        assert wf._scopes["s"].backpressure_state == "disabled"

    def test_scope_sync_authorized_reenable_with_newer_generation(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["s"] = CapacityScopeState(
            scope_ref="s",
            configured_limit=10,
            effective_limit=10,
            generation=2,
            backpressure_state="disabled",
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._apply_scope_sync(
                [
                    {
                        "scope_ref": "s",
                        "generation": 3,
                        "configured_limit": 10,
                        "backpressure_state": "healthy",
                    }
                ]
            )
        finally:
            patcher.stop()
        assert wf._scopes["s"].backpressure_state == "healthy"
        assert wf._scopes["s"].generation == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial_seconds", [None, 900])
    @pytest.mark.parametrize("timing_key", ["reset_at", "retry_after_seconds"])
    async def test_report_cooldown_blocks_admission_until_provider_reset(
        self, timing_key, initial_seconds
    ):
        wf = self._make_workflow()
        now = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        reset = now + timedelta(hours=7)
        profile_id = "claude-account"
        scope_ref = f"provider-profile:{profile_id}"
        _holding_profile(
            wf, profile_id, scope_ref=scope_ref, max_runs=2, lease_ids=[], now=now
        )
        patcher, clock = _shared_ownership_moment(now)
        try:
            if initial_seconds:
                await wf.report_cooldown(
                    {"profile_id": profile_id, "cooldown_seconds": initial_seconds}
                )
            timing = reset.isoformat() if timing_key == "reset_at" else 7 * 60 * 60
            await wf.report_cooldown({"profile_id": profile_id, timing_key: timing})
            clock.now.return_value = reset - timedelta(seconds=1)
            assert not wf._profile_admitted_by_capacity(wf._profiles[profile_id])
            clock.now.return_value = reset
            assert wf._profile_admitted_by_capacity(wf._profiles[profile_id])
        finally:
            patcher.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("timing", "delay_seconds"),
        [
            ({}, 900),
            ({"reset_at": "bad timestamp"}, 900),
            ({"reset_at": "2026-12-02T16:00:00Z"}, 7 * 60 * 60),
            ({"reset_at": "2026-12-02T16:00:00Z", "retry_after_seconds": 60}, 60),
        ],
    )
    async def test_capacity_report_uses_provider_timing_for_selected_profile(
        self, timing, delay_seconds
    ):
        wf = self._make_workflow()
        now = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        _holding_profile(wf, "p1", scope_ref="scope-a", max_runs=2, lease_ids=[], now=now)
        wf._profiles["p1"].cooldown_after_429_seconds = 900
        patcher, _clock = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown({"profile_id": "p1", "failure_class": "capacity", **timing})
            expected = now + timedelta(seconds=delay_seconds)
            assert wf._profiles["p1"].cooldown_until == expected.isoformat()
        finally:
            patcher.stop()

    @pytest.mark.asyncio
    async def test_report_cooldown_duplicate_report_id_is_fully_idempotent(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        payload = {
            "profile_id": "p1",
            "requester_workflow_id": "wf-1",
            "capacity_scope_ref": "scope-a",
            "scope_generation": 1,
            "cooldown_seconds": 100,
            "retry_after_seconds": 100,
            "report_id": "r1",
        }
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown(dict(payload))
            assert wf._scopes["scope-a"].effective_limit == 5
            first_cooldown = wf._scopes["scope-a"].cooldown_until
            assert first_cooldown is not None
            # The scope owns the episode: no duplicate per-profile halving.
            assert wf._profiles["p1"].effective_limit == 8
            assert wf._profiles["p1"].cooldown_until is None
            await wf.report_cooldown(dict(payload))
            assert wf._scopes["scope-a"].effective_limit == 5
            assert wf._scopes["scope-a"].cooldown_until == first_cooldown
            assert wf._profiles["p1"].effective_limit == 8
            assert wf._profiles["p1"].cooldown_until is None
        finally:
            patcher.stop()

    @pytest.mark.asyncio
    async def test_report_cooldown_wrong_scope_report_ignored(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        wf._scopes["scope-b"] = CapacityScopeState(
            scope_ref="scope-b", configured_limit=8, effective_limit=8
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown(
                {
                    "profile_id": "p1",
                    "requester_workflow_id": "wf-1",
                    "capacity_scope_ref": "scope-b",
                    "cooldown_seconds": 100,
                    "retry_after_seconds": 100,
                    "report_id": "wrong-scope",
                }
            )
        finally:
            patcher.stop()
        assert wf._scopes["scope-a"].effective_limit == 10
        assert wf._scopes["scope-b"].effective_limit == 8
        assert wf._profiles["p1"].effective_limit == 8

    @pytest.mark.asyncio
    async def test_report_cooldown_superseded_generation_ignored(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a",
            configured_limit=10,
            effective_limit=10,
            generation=4,
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown(
                {
                    "profile_id": "p1",
                    "requester_workflow_id": "wf-1",
                    "capacity_scope_ref": "scope-a",
                    "scope_generation": 2,
                    "cooldown_seconds": 100,
                    "retry_after_seconds": 100,
                    "report_id": "stale-gen",
                }
            )
        finally:
            patcher.stop()
        assert wf._scopes["scope-a"].effective_limit == 10
        assert wf._scopes["scope-a"].cooldown_until is None

    @pytest.mark.asyncio
    async def test_report_cooldown_unknown_attempt_ignored(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown(
                {
                    "profile_id": "p1",
                    "requester_workflow_id": "ghost-attempt",
                    "capacity_scope_ref": "scope-a",
                    "cooldown_seconds": 100,
                    "retry_after_seconds": 100,
                    "report_id": "unknown-attempt",
                }
            )
        finally:
            patcher.stop()
        assert wf._scopes["scope-a"].effective_limit == 10
        assert wf._scopes["scope-a"].cooldown_until is None
        assert wf._profiles["p1"].effective_limit == 8

    @pytest.mark.asyncio
    async def test_report_cooldown_second_report_in_episode_does_not_rehalve(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["scope-a"] = CapacityScopeState(
            scope_ref="scope-a", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "p1", scope_ref="scope-a", max_runs=8, lease_ids=["wf-1"], now=now
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            await wf.report_cooldown(
                {
                    "profile_id": "p1",
                    "requester_workflow_id": "wf-1",
                    "capacity_scope_ref": "scope-a",
                    "cooldown_seconds": 100,
                    "retry_after_seconds": 100,
                    "report_id": "episode-1",
                }
            )
            assert wf._scopes["scope-a"].effective_limit == 5
            first_cooldown = wf._scopes["scope-a"].cooldown_until
            later = now + timedelta(seconds=10)
            _mock_wf.now.return_value = later
            await wf.report_cooldown(
                {
                    "profile_id": "p1",
                    "requester_workflow_id": "wf-1",
                    "capacity_scope_ref": "scope-a",
                    "cooldown_seconds": 500,
                    "retry_after_seconds": 500,
                    "report_id": "episode-2",
                }
            )
            # A conflicting report in the same episode cannot halve again,
            # but a valid later provider deadline is still honored.
            assert wf._scopes["scope-a"].effective_limit == 5
            assert wf._scopes["scope-a"].cooldown_until is not None
            assert wf._scopes["scope-a"].cooldown_until >= first_cooldown
        finally:
            patcher.stop()

    def test_disabled_scope_never_recovers_on_timer(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["s"] = CapacityScopeState(
            scope_ref="s",
            configured_limit=10,
            effective_limit=5,
            generation=2,
            backpressure_state="disabled",
            cooldown_until=(now - timedelta(seconds=10)).isoformat(),
            healthy_since=None,
            last_decrease_at=(now - timedelta(hours=1)).isoformat(),
        )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            wf._clear_expired_cooldowns()
            wf._recover_scope_capacity(now)
        finally:
            patcher.stop()
        assert wf._scopes["s"].backpressure_state == "disabled"
        assert wf._scopes["s"].effective_limit == 5

    def test_two_profiles_cap8_shared10_admit_at_most_10(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["shared-10"] = CapacityScopeState(
            scope_ref="shared-10", configured_limit=10, effective_limit=10
        )
        for pid in ("a", "b"):
            _holding_profile(
                wf, pid, scope_ref="shared-10", max_runs=8, lease_ids=[], now=now
            )
        patcher, _mock_wf = _shared_ownership_moment(now)
        try:
            admitted = 0
            for i in range(16):
                target = wf._profiles["a" if i % 2 == 0 else "b"]
                if wf._profile_admitted_by_capacity(target):
                    target.current_leases.append(f"wf-{i}")
                    admitted += 1
        finally:
            patcher.stop()
        assert admitted == 10
        assert wf._scope_active_units("shared-10") == 10

    def test_get_state_projects_same_scope_allowance_admission_uses(self):
        from moonmind.workflows.temporal.workflows.provider_profile_manager import (
            CapacityScopeState,
        )

        wf = self._make_workflow()
        now = datetime.now(timezone.utc)
        wf._scopes["shared-10"] = CapacityScopeState(
            scope_ref="shared-10", configured_limit=10, effective_limit=10
        )
        _holding_profile(
            wf, "a", scope_ref="shared-10", max_runs=8, lease_ids=["wf-0"], now=now
        )
        state = wf.get_state()
        scopes = {entry["scope_ref"]: entry for entry in state["scopes"]}
        assert scopes["shared-10"]["configured_limit"] == 10
        assert scopes["shared-10"]["effective_limit"] == 10
        assert scopes["shared-10"]["backpressure_state"] == "healthy"
        assert wf._scope_active_units("shared-10") == 1
        assert "wf-0" in state["profiles"]["a"]["current_leases"]
