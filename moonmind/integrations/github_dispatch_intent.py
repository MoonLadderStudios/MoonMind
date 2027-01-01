"""Core reconciliation contract for an admitted GitHub Actions occurrence.

The caller owns admission, provider credentials and the durable occurrence
row. A committed claim is required before any POST; lack of observed runs
is never evidence that an earlier delivery was not accepted. This module
has no token discovery, shell, timer or scheduler.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Mapping, Protocol, Literal, Any

Scalar = str | bool | int | float
_RESERVED = frozenset({'plan_only', 'expected_at', 'logical_slot', 'run_name'})


def _positive_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True)
class DispatchIntent:
    repository: str
    repository_id: int
    workflow_id: int
    ref: str
    logical_slot: str
    expected_at: datetime
    plan_only: bool
    inputs: Mapping[str, Scalar]

    def __post_init__(self):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', self.repository) or any(p in {'.', '..'} for p in self.repository.split('/')):
            raise ValueError('An admitted GitHub repository owner/name is required')
        if not _positive_id(self.repository_id) or not _positive_id(self.workflow_id):
            raise ValueError('Positive provider repository and workflow IDs are required')
        if not re.fullmatch(r'[A-Za-z0-9._/-]{1,255}', self.ref) or '..' in self.ref or self.ref.startswith('/') or self.ref.endswith('/'):
            raise ValueError('A fixed GitHub branch or tag is required')
        if not re.fullmatch(r'[A-Za-z0-9:._+-]{1,128}', self.logical_slot):
            raise ValueError('A bounded logical slot is required')
        if self.expected_at.tzinfo is None or self.expected_at.utcoffset() is None:
            raise ValueError('The expected occurrence must have a time zone')
        if type(self.plan_only) is not bool:
            raise ValueError('Dispatch mode must be explicit')
        inputs = dict(self.inputs)
        if len(inputs) > 6 or _RESERVED.intersection(inputs):
            raise ValueError('Inputs cannot override occurrence or mode')
        for key, value in inputs.items():
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,79}', key) or type(value) not in {str, int, float, bool}:
                raise ValueError('Workflow inputs must be bounded scalar values')
        if len(json.dumps(inputs, allow_nan=False).encode()) > 16_384:
            raise ValueError('Workflow inputs exceed the admitted bound')
        object.__setattr__(self, 'inputs', MappingProxyType(inputs))
        object.__setattr__(self, 'expected_at', self.expected_at.astimezone(timezone.utc))

    @property
    def effect_key(self) -> str:
        data = [self.repository_id, self.workflow_id, self.ref, self.logical_slot,
                self.expected_at.isoformat(), self.plan_only]
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    @property
    def run_name(self) -> str:
        """The receiving workflow must declare this exact run-name contract."""
        encoded = json.dumps(dict(self.inputs), sort_keys=True, separators=(',', ':'))
        digest = hashlib.sha256(f'{self.effect_key}:{encoded}'.encode()).hexdigest()
        return f'mm-dispatch-{digest}'

    @property
    def dispatch_inputs(self) -> dict[str, Scalar]:
        return {**self.inputs, 'plan_only': self.plan_only,
                'expected_at': self.expected_at.isoformat().replace('+00:00', 'Z'),
                'logical_slot': self.logical_slot, 'run_name': self.run_name}


class OccurrenceStore(Protocol):
    async def known_run_id(self, key: str) -> int | None:
        """Read retained evidence without creating or modifying a claim."""

    async def claim(self, key: str) -> tuple[bool, int | None]:
        """Atomically commit exclusive intent and return (may POST, known run ID)."""

    async def record_run(self, key: str, run_id: int) -> None:
        """Durably record the returned or reconciled run ID; never overwrite."""


class AdmittedActions(Protocol):
    async def post(self, intent: DispatchIntent) -> int | None:
        """Dispatch the intent, returning the provider's run ID if supplied."""

    async def list_runs(self, intent: DispatchIntent) -> list[Mapping[str, Any]]:
        """Return the complete bounded reconciliation inventory or raise."""

    async def get_run(self, run_id: int) -> Mapping[str, Any]:
        """Read exact provider metadata for the retained run ID."""


@dataclass(frozen=True)
class DispatchReceipt:
    state: Literal['accepted', 'uncertain']
    run_id: int | None = None
    reason: str | None = None
    created_at: str | None = None
    actor: str | None = None
    status: str | None = None


def _verified_receipt(intent: DispatchIntent, run_id: int, run: Mapping[str, Any]) -> DispatchReceipt:
    repository = run.get('repository')
    actor = run.get('actor')
    if (not isinstance(repository, Mapping) or repository.get('id') != intent.repository_id
        or run.get('id') != run_id or run.get('workflow_id') != intent.workflow_id
        or run.get('head_branch') != intent.ref or run.get('event') != 'workflow_dispatch'
        or run.get('display_title') != intent.run_name or not isinstance(actor, Mapping)
        or not isinstance(actor.get('login'), str) or not actor['login']
        or not isinstance(run.get('status'), str) or not run['status']):
        return DispatchReceipt('uncertain', run_id, 'provider_run_identity_mismatch')
    try:
        created = datetime.fromisoformat(str(run['created_at']).replace('Z', '+00:00'))
        if created.tzinfo is None:
            raise ValueError
    except (KeyError, ValueError):
        return DispatchReceipt('uncertain', run_id, 'invalid_provider_creation_time')
    return DispatchReceipt('accepted', run_id, created_at=created.isoformat(), actor=actor['login'], status=run['status'])


async def dispatch_once(intent: DispatchIntent, occurrence: OccurrenceStore, actions: AdmittedActions) -> DispatchReceipt:
    """One authorized attempt or reconcile-only continuation.

    Read/permission checks belong to the admitted Actions client before entry.
    A claim that loses its worker before POST deliberately stays uncertain.
    Bounded retries can repeat this function but cannot erase that claim.
    """
    key = intent.effect_key
    known_id = await occurrence.known_run_id(key)
    if known_id is None:
        # The first inventory read is not an external effect. A failed GET
        # must not consume the occurrence's only permitted POST attempt.
        try:
            listed = await actions.list_runs(intent)
            matching = [run for run in listed if run.get('display_title') == intent.run_name]
        except Exception:
            return DispatchReceipt('uncertain', reason='provider_reconciliation_unavailable')
        if len(matching) > 1:
            # Positive ambiguous evidence is different from a failed read:
            # quarantine this occurrence from future POSTs, even if listings
            # later return fewer candidates.
            await occurrence.claim(key)
            return DispatchReceipt('uncertain', reason='multiple_correlated_runs')
        found_id = None
        if matching:
            found = matching[0]
            found_id = found.get('id')
            if not _positive_id(found_id) or _verified_receipt(intent, found_id, found).state != 'accepted':
                await occurrence.claim(key)
                return DispatchReceipt('uncertain', reason='provider_run_identity_mismatch')
        # Competing workers can both complete the read, but only one can
        # commit this exclusive claim. Commit immediately before any POST.
        may_post, known_id = await occurrence.claim(key)
        if may_post and known_id is not None:
            raise ValueError('New dispatch claim cannot already have a run ID')
        if found_id is not None:
            if known_id is not None and known_id != found_id:
                return DispatchReceipt('uncertain', known_id, 'multiple_correlated_runs')
            await occurrence.record_run(key, found_id)
            known_id = found_id
        elif may_post:
            try:
                run_id = await actions.post(intent)
            except Exception:
                return DispatchReceipt('uncertain', reason='dispatch_response_unavailable')
            if run_id is not None:
                if not _positive_id(run_id):
                    return DispatchReceipt('uncertain', reason='invalid_provider_run_id')
                await occurrence.record_run(key, run_id)
                known_id = run_id
    if known_id is None:
        return DispatchReceipt('uncertain', reason='no_correlated_run_yet')
    try:
        run = await actions.get_run(known_id)
    except Exception:
        return DispatchReceipt('uncertain', known_id, 'provider_run_read_unavailable')
    return _verified_receipt(intent, known_id, run)
