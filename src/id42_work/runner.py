"""The work runner (specification 5.5, 5.6, 8, 9, 10).

``WorkRunner.run`` drives one execution from creation to a terminal or waiting state:

1. verify the actor, resolve the binding, validate and fingerprint the input;
2. evaluate the policy and reserve the idempotency scope;
3. create the execution and move it through the state machine, persisting every
   transition with compare-and-set and emitting exactly one event per transition;
4. apply approval gates, run the executor through a restricted context whose
   capability calls are journaled, validate the output and record evidence.

Approval decisions, resumption and cancellation arrive in milestone M4. Until a
reviewer can decide, an execution that hits a gate stays waiting: gates are never
skipped.
"""

import asyncio
import contextlib
import logging
import os
import threading
from collections.abc import AsyncGenerator, Generator, Iterable, Mapping
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from id42_work._invoker import ActionInvoker, RunState, make_validation_invoke
from id42_work._recorder import ExecutionRecorder
from id42_work._time import Clock, utc_now
from id42_work.actors import ActorAuthority, TrustedActor
from id42_work.approvals.manager import ApprovalManager
from id42_work.approvals.models import (
    OUTCOME_ACTION_ID,
    START_ACTION_ID,
    Approval,
    ApprovalStatus,
)
from id42_work.canonical import digest
from id42_work.context import ExecutionSuspended, RunContext, ValidatorContext
from id42_work.contracts import PolicyResolver, Validator
from id42_work.definitions import Work
from id42_work.error_info import describe_validation_error
from id42_work.events.dispatcher import EventDispatcher
from id42_work.events.models import EventType, WorkEvent
from id42_work.events.redaction import Redactor, default_redactor
from id42_work.evidence.models import Evidence, EvidenceType
from id42_work.exceptions import (
    ConcurrentModificationError,
    ExecutionError,
    ExecutionFailedError,
    IdempotencyConflictError,
    InputValidationError,
    NonDeterministicExecutionError,
    PolicyDeniedError,
    StorageError,
    UncertainOutcomeError,
    WorkDefinitionError,
)
from id42_work.execution import Execution, ExecutionErrorInfo
from id42_work.identifiers import RECORD_CAPABILITY, cancel_grant, resume_grant
from id42_work.journal import JournalEntry, JournalStatus
from id42_work.outcomes.models import Outcome, Severity, ValidationResult
from id42_work.outcomes.validators import validate_output_schema
from id42_work.policy.engine import PolicyEngine
from id42_work.policy.models import ApprovalGate, PolicyDecision
from id42_work.policy.registry import CapabilityRegistry
from id42_work.reconciliation.service import ReconciliationService
from id42_work.registry import WorkBinding, WorkRegistry
from id42_work.states import ExecutionStatus
from id42_work.storage.protocols import (
    ExecutionListQuery,
    IdempotencyRecord,
    IdempotencyScope,
    Storage,
)

_logger = logging.getLogger("id42_work.runner")
_MAX_REASON = 256
_JSON = TypeAdapter(JsonValue)

S = ExecutionStatus
_UNSAFE_ON_VALIDATE = frozenset(
    {
        JournalStatus.PENDING_APPROVAL,
        JournalStatus.IN_FLIGHT,
        JournalStatus.UNCERTAIN,
        JournalStatus.NOT_APPLIED,
        JournalStatus.ABANDONED,
    }
)
_UNCERTAIN_JOURNAL = frozenset({JournalStatus.IN_FLIGHT, JournalStatus.UNCERTAIN})


class _ValidationFailure:
    """A recovery attempt that already stored ``VALIDATION_FAILED``."""

    __slots__ = ("execution",)

    def __init__(self, execution: Execution) -> None:
        self.execution = execution


def _validating_resume_payload(actor_id: str) -> dict[str, JsonValue]:
    return {"resumed_by": actor_id, "interrupted": True, "phase": "validating"}


class WorkRunner:
    """Runs registered works under host-resolved policies.

    ``resume_claim_ttl`` is how long a live SQLite process keeps a resume claim.
    PostgreSQL holds that claim until the connection closes instead. Keep the TTL
    longer than the work's own timeout: after it elapses, another process may take
    a claim whose pid is still alive.
    """

    def __init__(
        self,
        *,
        registry: WorkRegistry,
        policies: PolicyResolver,
        capabilities: CapabilityRegistry,
        actor_authority: ActorAuthority,
        storage: Storage,
        clock: Clock = utc_now,
        redactor: Redactor = default_redactor,
        dispatcher: EventDispatcher | None = None,
        idempotency_wait: timedelta = timedelta(seconds=2),
        resume_claim_ttl: timedelta = timedelta(hours=1),
    ) -> None:
        self._registry = registry
        self._authority = actor_authority
        self._idempotency_wait = idempotency_wait
        self._rec = ExecutionRecorder(
            storage=storage,
            capabilities=capabilities,
            clock=clock,
            redactor=redactor,
            dispatcher=dispatcher or EventDispatcher(),
        )
        self._engine = PolicyEngine(
            resolver=policies, capabilities=capabilities, actor_authority=actor_authority
        )
        if resume_claim_ttl <= timedelta(0):
            msg = "resume_claim_ttl must be positive"
            raise ValueError(msg)
        self._resume_claim_ttl = resume_claim_ttl
        self._lease_owner = f"{os.getpid()}:{uuid4()}"
        self._approvals = ApprovalManager(recorder=self._rec, actor_authority=actor_authority)
        self._reconciliation = ReconciliationService(
            recorder=self._rec, authority=actor_authority, registry=registry
        )
        self._driving: set[UUID] = set()
        self._driving_lock = threading.Lock()

    # ------------------------------------------------------------------ public API

    @property
    def approvals(self) -> ApprovalManager:
        """List, approve, reject and expire approvals."""
        return self._approvals

    @property
    def reconciliation(self) -> ReconciliationService:
        """Probe and decide uncertain capability calls. Not an MCP tool."""
        return self._reconciliation

    @property
    def dispatcher(self) -> EventDispatcher:
        """Subscribe here to receive events after they are persisted."""
        return self._rec.dispatcher

    async def run(
        self,
        *,
        work_id: str,
        version: str,
        input_data: BaseModel | Mapping[str, object],
        actor: object,
        idempotency_key: str | None = None,
        constraints: Iterable[str] | None = None,
    ) -> Execution:
        """Start (or, for a repeated idempotency key, return) an execution.

        Returns the execution in its resulting state for every business outcome.
        Raises ``UntrustedActorError``, ``WorkRegistrationError``,
        ``InputValidationError`` or ``IdempotencyConflictError`` before any execution
        is created; raises ``StorageError`` on storage failures. If another process
        already holds the resume claim, the new execution is left in ``READY``.
        """
        trusted = self._authority.verify(actor, now=self._rec.now())
        binding = self._registry.get(work_id, version)
        work = binding.work
        validated = _validate_input(binding, input_data)
        fingerprint = _fingerprint(validated)
        scope = _scope(trusted, work_id, version, idempotency_key)

        decision = self._engine.evaluate(
            work, trusted, constraints=constraints, now=self._rec.now()
        )
        if decision.allowed and decision.idempotency_key_required and scope is None:
            msg = f"work {work.ref} has side-effecting capabilities: an idempotency_key is required"
            raise InputValidationError(msg)

        execution_id = uuid4()
        reserved_scope: IdempotencyScope | None = None
        if scope is not None:
            existing = await self._reserve(scope, fingerprint, execution_id)
            if existing is not None:
                return existing
            reserved_scope = scope

        try:
            input_reference = await self._rec.storage.inputs.put(execution_id, validated)
            now = self._rec.now()
            execution = Execution(
                execution_id=execution_id,
                work_id=work.id,
                work_version=work.version,
                definition_digest=binding.definition_digest,
                actor_id=trusted.actor_id,
                tenant_id=trusted.tenant_id,
                input_fingerprint=fingerprint,
                input_reference=input_reference,
                idempotency_key=idempotency_key,
                created_at=now,
                updated_at=now,
            )
            execution = await self._rec.create_execution(
                execution,
                {
                    "work_id": work.id,
                    "work_version": work.version,
                    "definition_digest": binding.definition_digest,
                    "input_fingerprint": fingerprint,
                    "idempotent": scope is not None,
                },
            )
        except BaseException:
            if reserved_scope is not None:
                await _release_reservation(self._rec.storage, reserved_scope, execution_id)
            raise
        await self._rec.add_evidence(
            execution_id,
            EvidenceType.INPUT_REFERENCE,
            source="runner",
            content_reference=input_reference,
            content_digest=fingerprint,
        )
        execution = await self._rec.transition(
            execution,
            S.POLICY_CHECK,
            EventType.POLICY_EVALUATED,
            {
                "allowed": decision.allowed,
                "reasons": list(decision.reasons),
                "policy_id": decision.policy_id,
                "policy_version": decision.policy_version,
                "effective_autonomy": (
                    decision.effective_autonomy.value if decision.effective_autonomy else None
                ),
            },
        )
        if not decision.allowed:
            return await self._rec.transition(
                execution,
                S.DENIED,
                EventType.EXECUTION_DENIED,
                {"reasons": list(decision.reasons)},
                reason="policy_denied",
                policy_id=decision.policy_id,
                policy_version=decision.policy_version,
                policy_reasons=decision.reasons,
                error=decision.error,
            )
        execution = await self._rec.transition(
            execution,
            S.READY,
            EventType.EXECUTION_AUTHORIZED,
            {
                "granted_capabilities": _json_list(sorted(decision.granted_capabilities)),
                "gates": [
                    {"gate": g.gate.value, "capability": g.capability}
                    for g in decision.required_gates
                ],
            },
            policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            effective_autonomy=decision.effective_autonomy,
            granted_capabilities=decision.granted_capabilities,
        )
        async with self._exclusive(execution.execution_id) as claimed:
            if not claimed:
                return execution
            return await self._drive(execution, binding, validated, decision)

    def run_sync(
        self,
        *,
        work_id: str,
        version: str,
        input_data: BaseModel | Mapping[str, object],
        actor: object,
        idempotency_key: str | None = None,
        constraints: Iterable[str] | None = None,
    ) -> Execution:
        """Synchronous ``run``. Refuses to run inside an active event loop."""
        _ensure_no_running_loop("run_sync")
        return asyncio.run(
            self.run(
                work_id=work_id,
                version=version,
                input_data=input_data,
                actor=actor,
                idempotency_key=idempotency_key,
                constraints=constraints,
            )
        )

    async def get(self, execution_id: UUID) -> Execution | None:
        """The current record of an execution."""
        return await self._rec.storage.executions.get(execution_id)

    async def events(self, execution_id: UUID) -> tuple[WorkEvent, ...]:
        """Events of an execution, in sequence order."""
        return await self._rec.storage.events.list(execution_id)

    async def evidence(self, execution_id: UUID) -> tuple[Evidence, ...]:
        """Evidence recorded for an execution."""
        return await self._rec.storage.evidence.list(execution_id)

    async def journal(self, execution_id: UUID) -> tuple[JournalEntry, ...]:
        """Action journal of an execution."""
        return await self._rec.storage.executions.list_journal(execution_id)

    async def approvals_for(self, execution_id: UUID) -> tuple[Approval, ...]:
        """Approvals requested for an execution."""
        return await self._rec.storage.approvals.list_for_execution(execution_id)

    async def list_executions(
        self, query: ExecutionListQuery | None = None
    ) -> tuple[Execution, ...]:
        """Executions in storage, ordered by creation time and then by id.

        With no query, every execution is returned and nothing is filtered by actor.
        A caller that serves an untrusted client must pass a query for that client,
        or filter this list itself, before handing the rows over.
        """
        return await self._rec.storage.executions.list(query)

    def registered_works(self) -> tuple[Work, ...]:
        """Works currently registered, sorted by id and version. No executable code."""
        refs = self._registry.refs()
        return tuple(self._registry.get(ref.id, ref.version).work for ref in refs)

    async def resume(
        self,
        execution_id: UUID,
        *,
        actor: object,
        constraints: Iterable[str] | None = None,
    ) -> Execution:
        """Continue a ``READY`` execution, or recover ``RUNNING`` or ``VALIDATING``.

        The executor runs again from the start: journaled actions are replayed, not
        repeated, and an action whose parameters changed needs a new approval. The policy
        is evaluated again with the current policy and the resuming actor's grants.

        A ``RUNNING`` execution means the previous process stopped while driving it.
        A capability call left ``IN_FLIGHT`` is probed when its provider defines
        ``reconcile``. ``APPLIED`` is journaled as ``SUCCEEDED`` and replayed.
        ``NOT_APPLIED`` is retried with the same operation id. Otherwise the call
        becomes ``UNCERTAIN`` and the execution ends ``FAILED`` with
        ``requires_reconciliation``; the provider's ``invoke`` is not called.
        A ``context.record`` left ``IN_FLIGHT`` is computed again: its result was
        never returned, and capability calls it already completed are replayed. A
        second call does not drive the execution when this process, or another
        process, already holds the claim.

        A ``FAILED`` or ``VALIDATION_FAILED`` execution that still requires
        reconciliation is probed again. When no capability call is left ``IN_FLIGHT``
        or ``UNCERTAIN``, and none was abandoned, the execution moves to ``READY``
        and continues. An abandoned call stays failed.

        A ``VALIDATING`` execution means the previous process stopped after the executor
        returned, while validators were running. The output was not stored. Resume
        replays the executor to rebuild it. A journaled capability call and a stored
        ``context.record`` are returned from the journal; the provider is not called
        again, and a record with no stored result is not computed again. Validators
        then run again under ``execution_limits.timeout``. The execution is already
        ``VALIDATING``, so resume does not enter that state again. A policy denial, an
        unsafe journal entry, or a replay that is not a pure replay ends
        ``VALIDATION_FAILED`` without calling the provider. An ``IN_FLIGHT`` capability
        call is still marked ``UNCERTAIN``.

        A second call does not drive the execution when this process, or another
        process, already holds the claim.

        ``actor`` must be the execution's actor (same tenant) or hold
        ``resume:<work_id>`` in the same tenant. Any other state is returned unchanged.

        Raises ``UntrustedActorError``, ``PolicyDeniedError`` (``resume_not_allowed``),
        ``ExecutionError`` (unknown execution), ``WorkDefinitionError`` (the definition
        was replaced) or ``StorageError``. A policy that denies a crashed ``RUNNING``
        execution fails it (``policy_denied_on_resume``) because ``RUNNING`` cannot
        move to ``DENIED``. The same denial of a crashed ``VALIDATING`` execution ends
        ``VALIDATION_FAILED``, because that state cannot move to ``DENIED`` or ``FAILED``.
        """
        trusted = self._authority.verify(actor, now=self._rec.now())
        execution = await self._load(execution_id)
        _check_operator(trusted, execution, resume_grant(execution.work_id), "resume")
        await self._approvals.expire_for_execution(execution_id)
        execution = await self._load(execution_id)
        if (
            execution.status in {S.FAILED, S.VALIDATION_FAILED}
            and execution.requires_reconciliation
        ):
            execution = await self._reopen_if_reconciled(execution, trusted)
        if execution.status is S.RUNNING:
            return await self._resume_interrupted(execution, trusted, constraints)
        if execution.status is S.VALIDATING:
            return await self._resume_validating(execution, trusted, constraints)
        if execution.status is not S.READY:
            return execution
        binding, validated = await self._open_for_resume(execution)
        async with self._exclusive(execution_id) as claimed:
            if not claimed:
                return execution
            decision = self._engine.evaluate(
                binding.work, trusted, constraints=constraints, now=self._rec.now()
            )
            await self._rec.emit(
                execution,
                EventType.EXECUTION_RESUMED,
                {"resumed_by": trusted.actor_id, "allowed": decision.allowed},
            )
            if not decision.allowed:
                return await self._rec.transition(
                    execution,
                    S.DENIED,
                    EventType.EXECUTION_DENIED,
                    {"reasons": list(decision.reasons)},
                    reason="policy_denied_on_resume",
                    policy_reasons=decision.reasons,
                    granted_capabilities=frozenset[str](),
                    error=decision.error,
                )
            return await self._drive(
                execution,
                binding,
                validated,
                decision,
                first_changes={
                    "policy_id": decision.policy_id,
                    "policy_version": decision.policy_version,
                    "effective_autonomy": decision.effective_autonomy,
                },
            )

    def resume_sync(
        self,
        execution_id: UUID,
        *,
        actor: object,
        constraints: Iterable[str] | None = None,
    ) -> Execution:
        """Synchronous ``resume``. Refuses to run inside an active event loop."""
        _ensure_no_running_loop("resume_sync")
        return asyncio.run(self.resume(execution_id, actor=actor, constraints=constraints))

    async def cancel(
        self, execution_id: UUID, *, actor: object, reason: str = "cancelled"
    ) -> Execution:
        """Cancel an execution that is not running (specification 4.3).

        Allowed from ``CREATED``, ``READY``, ``WAITING_APPROVAL`` and ``WAITING_REVIEW``;
        open approvals are invalidated. Terminal executions are returned unchanged.
        ``actor`` must be the execution's actor or hold ``cancel:<work_id>`` in the same
        tenant.

        Raises ``UntrustedActorError``, ``PolicyDeniedError`` (``cancel_not_allowed``),
        ``ExecutionError`` (unknown execution, invalid reason) or
        ``InvalidStateTransitionError`` (running or validating).
        """
        trusted = self._authority.verify(actor, now=self._rec.now())
        if not reason.strip() or len(reason) > _MAX_REASON:
            msg = f"reason must be non-blank and at most {_MAX_REASON} characters"
            raise ExecutionError(msg, execution_id=execution_id)
        execution = await self._load(execution_id)
        _check_operator(trusted, execution, cancel_grant(execution.work_id), "cancel")
        if execution.is_terminal:
            return execution
        cancelled = await self._rec.transition(
            execution,
            S.CANCELLED,
            EventType.EXECUTION_CANCELLED,
            {"cancelled_by": trusted.actor_id},
            reason=reason,
        )
        for approval in await self._rec.storage.approvals.list_for_execution(execution_id):
            if approval.status in {ApprovalStatus.PENDING, ApprovalStatus.GRANTED}:
                with contextlib.suppress(ConcurrentModificationError):
                    await self._rec.retire(
                        cancelled,
                        approval,
                        ApprovalStatus.INVALIDATED,
                        EventType.APPROVAL_INVALIDATED,
                    )
        return cancelled

    def cancel_sync(
        self, execution_id: UUID, *, actor: object, reason: str = "cancelled"
    ) -> Execution:
        """Synchronous ``cancel``. Refuses to run inside an active event loop."""
        _ensure_no_running_loop("cancel_sync")
        return asyncio.run(self.cancel(execution_id, actor=actor, reason=reason))

    async def expire_due(self, now: datetime | None = None) -> int:
        """Expire due approvals (see ``ApprovalManager.expire_due``)."""
        return await self._approvals.expire_due(now)

    # ------------------------------------------------------------------ claims

    async def _load(self, execution_id: UUID) -> Execution:
        execution = await self._rec.storage.executions.get(execution_id)
        if execution is None:
            msg = f"execution {execution_id} does not exist"
            raise ExecutionError(msg, execution_id=execution_id)
        return execution

    @contextlib.contextmanager
    def _claim(self, execution_id: UUID) -> Generator[bool]:
        """Mark an execution as driven by this runner; yields ``False`` if it already is.

        Scope: one process. :meth:`_exclusive` also takes the storage claim, which
        other processes can see.
        """
        with self._driving_lock:
            claimed = execution_id not in self._driving
            if claimed:
                self._driving.add(execution_id)
        try:
            yield claimed
        finally:
            if claimed:
                with self._driving_lock:
                    self._driving.discard(execution_id)

    @contextlib.asynccontextmanager
    async def _exclusive(self, execution_id: UUID) -> AsyncGenerator[bool]:
        """Yield ``True`` when this runner may drive ``execution_id``.

        The in-process claim stops two tasks here. The storage claim stops another
        process. Both are released on the way out, including when the body raises.
        """
        with self._claim(execution_id) as in_process:
            if not in_process:
                yield False
                return
            acquired = await self._rec.storage.claim_resume(
                execution_id,
                self._lease_owner,
                now=self._rec.now(),
                ttl=self._resume_claim_ttl,
            )
            try:
                yield acquired
            finally:
                if acquired:
                    await self._rec.storage.release_resume(execution_id, self._lease_owner)

    # ------------------------------------------------------------------ driving

    async def _open_for_resume(self, execution: Execution) -> tuple[WorkBinding, BaseModel]:
        """Resolve the original definition and the stored input."""
        execution_id = execution.execution_id
        binding = self._registry.get(execution.work_id, execution.work_version)
        if binding.definition_digest != execution.definition_digest:
            msg = (
                f"work {binding.work.ref} was replaced after execution {execution_id} "
                "started; it cannot be resumed"
            )
            raise WorkDefinitionError(msg, execution_id=execution_id)
        validated = await self._rec.storage.inputs.get(execution.input_reference)
        if validated is None:
            msg = f"input of execution {execution_id} is not available"
            raise StorageError(msg, execution_id=execution_id)
        return binding, validated

    async def _resume_interrupted(
        self,
        execution: Execution,
        actor: TrustedActor,
        constraints: Iterable[str] | None,
    ) -> Execution:
        """Recover a ``RUNNING`` execution whose driver is gone."""
        binding, validated = await self._open_for_resume(execution)
        async with self._exclusive(execution.execution_id) as claimed:
            if not claimed:
                return execution
            journal = await self._rec.storage.executions.list_journal(execution.execution_id)
            in_flight = [
                entry
                for entry in journal
                if entry.status is JournalStatus.IN_FLIGHT and entry.capability != RECORD_CAPABILITY
            ]
            if in_flight:
                in_flight = await self._reconciliation.probe(
                    execution, in_flight, actor_id=actor.actor_id
                )
            if in_flight:
                await self._rec.emit(
                    execution,
                    EventType.EXECUTION_RESUMED,
                    {"resumed_by": actor.actor_id, "interrupted": True},
                )
                for entry in in_flight:
                    if entry.status is JournalStatus.IN_FLIGHT:
                        await self._rec.mark_action_uncertain(execution, entry)
                names = ", ".join(repr(entry.action_id) for entry in in_flight)
                msg = f"actions {names} have an uncertain outcome; reconciliation required"
                return await self._rec.fail(
                    execution,
                    UncertainOutcomeError(msg, execution_id=execution.execution_id),
                    "uncertain_outcome",
                    reconcile=True,
                )
            decision = self._engine.evaluate(
                binding.work, actor, constraints=constraints, now=self._rec.now()
            )
            await self._rec.emit(
                execution,
                EventType.EXECUTION_RESUMED,
                {
                    "resumed_by": actor.actor_id,
                    "allowed": decision.allowed,
                    "interrupted": True,
                },
            )
            if not decision.allowed:
                msg = f"policy denied resuming execution {execution.execution_id}"
                denied = execution.model_copy(
                    update={
                        "policy_reasons": decision.reasons,
                        "granted_capabilities": frozenset[str](),
                    }
                )
                return await self._rec.fail(
                    denied,
                    PolicyDeniedError(
                        msg, execution_id=execution.execution_id, reasons=decision.reasons
                    ),
                    "policy_denied_on_resume",
                    reconcile=False,
                )
            current = execution.model_copy(
                update={
                    "policy_id": decision.policy_id,
                    "policy_version": decision.policy_version,
                    "effective_autonomy": decision.effective_autonomy,
                    "granted_capabilities": decision.granted_capabilities,
                }
            )
            return await self._drive(current, binding, validated, decision, already_running=True)

    async def _reopen_if_reconciled(self, execution: Execution, actor: TrustedActor) -> Execution:
        """Probe a failed uncertain execution and continue it when every call is settled.

        The execution is returned unchanged when a call is still uncertain, a call
        was abandoned, or another driver holds the claim. A definition that was
        replaced is refused only once continuation is otherwise possible.
        """
        async with self._exclusive(execution.execution_id) as claimed:
            if not claimed:
                return execution
            current = await self._load(execution.execution_id)
            if current.status not in {S.FAILED, S.VALIDATION_FAILED}:
                return current
            if not current.requires_reconciliation:
                return current
            journal = await self._rec.storage.executions.list_journal(current.execution_id)
            unresolved = [
                entry
                for entry in journal
                if entry.status in {JournalStatus.IN_FLIGHT, JournalStatus.UNCERTAIN}
                and entry.capability != RECORD_CAPABILITY
            ]
            if unresolved:
                await self._reconciliation.probe(current, unresolved, actor_id=actor.actor_id)
                journal = await self._rec.storage.executions.list_journal(current.execution_id)
            if self._reconciliation.blocked(journal):
                return current
            await self._open_for_resume(current)
            return await self._rec.transition(
                current,
                S.READY,
                EventType.EXECUTION_REOPENED,
                {"resumed_by": actor.actor_id},
                reason="reconciliation_resolved",
                error=None,
                outcome=None,
            )

    async def _resume_validating(
        self,
        execution: Execution,
        actor: TrustedActor,
        constraints: Iterable[str] | None,
    ) -> Execution:
        """Recover a ``VALIDATING`` execution whose driver died during validators.

        The side effect is already journaled. The executor is replayed only to rebuild
        the output, then validators run again. There is no second transition into
        ``VALIDATING``.
        """
        binding, validated = await self._open_for_resume(execution)
        async with self._exclusive(execution.execution_id) as claimed:
            if not claimed:
                return execution
            journal = await self._rec.storage.executions.list_journal(execution.execution_id)
            blocked = [
                entry
                for entry in journal
                if entry.status in _UNSAFE_ON_VALIDATE
                and not (
                    entry.status is JournalStatus.IN_FLIGHT
                    and entry.capability == RECORD_CAPABILITY
                )
            ]
            if blocked:
                await self._rec.emit(
                    execution,
                    EventType.EXECUTION_RESUMED,
                    _validating_resume_payload(actor.actor_id),
                )
                return await self._fail_blocked_validation(execution, blocked)
            decision = self._engine.evaluate(
                binding.work, actor, constraints=constraints, now=self._rec.now()
            )
            await self._rec.emit(
                execution,
                EventType.EXECUTION_RESUMED,
                {**_validating_resume_payload(actor.actor_id), "allowed": decision.allowed},
            )
            if not decision.allowed:
                msg = f"policy denied resuming execution {execution.execution_id}"
                denied = execution.model_copy(
                    update={
                        "policy_reasons": decision.reasons,
                        "granted_capabilities": frozenset[str](),
                    }
                )
                return await self._close_validation(
                    denied,
                    PolicyDeniedError(
                        msg, execution_id=execution.execution_id, reasons=decision.reasons
                    ),
                    "policy_denied_on_resume",
                    reconcile=False,
                    payload={"reasons": _json_list(decision.reasons)},
                )
            current = execution.model_copy(
                update={
                    "policy_id": decision.policy_id,
                    "policy_version": decision.policy_version,
                    "effective_autonomy": decision.effective_autonomy,
                    "granted_capabilities": decision.granted_capabilities,
                }
            )
            replayed = await self._replay_output(current, binding, validated, decision)
            if isinstance(replayed, _ValidationFailure):
                return replayed.execution
            unfinished = [
                entry.action_id
                for entry in await self._rec.storage.executions.list_journal(execution.execution_id)
                if entry.status is JournalStatus.IN_FLIGHT
            ]
            if unfinished:
                names = ", ".join(repr(action_id) for action_id in unfinished)
                msg = (
                    f"records {names} have no stored result; "
                    "validation recovery will not compute them"
                )
                return await self._close_validation(
                    current,
                    NonDeterministicExecutionError(msg, execution_id=execution.execution_id),
                    "non_deterministic",
                    reconcile=False,
                )
            return await self._finish_validation(current, binding, validated, decision, replayed)

    async def _fail_blocked_validation(
        self, execution: Execution, blocked: list[JournalEntry]
    ) -> Execution:
        """Fail closed when the journal is not safe to replay. Do not call a provider."""
        for entry in blocked:
            if entry.status is JournalStatus.IN_FLIGHT:
                await self._rec.mark_action_uncertain(execution, entry)
        reconcile = any(entry.status in _UNCERTAIN_JOURNAL for entry in blocked)
        names = ", ".join(repr(entry.action_id) for entry in blocked)
        if reconcile:
            msg = f"actions {names} have an uncertain outcome; reconciliation required"
            error: BaseException = UncertainOutcomeError(msg, execution_id=execution.execution_id)
            reason = "uncertain_outcome"
        else:
            msg = f"actions {names} were not completed before validation"
            error = NonDeterministicExecutionError(msg, execution_id=execution.execution_id)
            reason = "non_deterministic"
        return await self._close_validation(execution, error, reason, reconcile=reconcile)

    async def _replay_output(
        self,
        execution: Execution,
        binding: WorkBinding,
        validated: BaseModel,
        decision: PolicyDecision,
    ) -> object:
        """Replay the executor. Return the output, or a failure that was already stored.

        The replay has its own ``execution_limits.timeout`` budget, separate from the
        validation budget, the same split the first run uses. The provider is not
        called.
        """
        state = RunState()
        invoker = ActionInvoker(self._rec, execution, decision, state, replay_only=True)
        context = RunContext(
            execution_id=execution.execution_id,
            work_id=execution.work_id,
            work_version=execution.work_version,
            actor_id=execution.actor_id,
            tenant_id=execution.tenant_id,
            granted_capabilities=decision.granted_capabilities,
            invoke=invoker,
            new_evidence_id=uuid4,
            record=invoker.record,
            capability_specs=self._rec.capabilities.specs,
        )
        limit = decision.execution_limits.timeout
        timeout_cm = asyncio.timeout(limit.total_seconds() if limit else None)
        output: object = None
        failure: BaseException | None = None
        try:
            async with timeout_cm:
                output = await _execute(binding, validated, context)
        except Exception as error:  # noqa: BLE001 - replay errors fail the validation closed
            failure = error
        if state.violation is not None:
            return _ValidationFailure(
                await self._close_validation(
                    execution,
                    state.violation,
                    state.violation_reason,
                    reconcile=state.reconcile,
                )
            )
        if failure is not None:
            reason = "timeout" if timeout_cm.expired() else "executor_error"
            return _ValidationFailure(
                await self._close_validation(execution, failure, reason, reconcile=False)
            )
        return output

    async def _close_validation(
        self,
        execution: Execution,
        error: BaseException,
        reason: str,
        *,
        reconcile: bool,
        payload: dict[str, JsonValue] | None = None,
    ) -> Execution:
        """End validation as ``VALIDATION_FAILED`` together with its event.

        ``VALIDATING`` cannot move to ``FAILED`` or ``DENIED``. The error is kept on
        the record so ``requires_reconciliation`` stays visible.
        """
        info = ExecutionErrorInfo.from_exception(error, requires_reconciliation=reconcile)
        _logger.warning(
            "validation recovery failed closed",
            extra={"execution.id": str(execution.execution_id), "reason": reason},
        )
        body: dict[str, JsonValue] = {
            "verified": False,
            "error_type": info.type,
            "requires_reconciliation": reconcile,
        }
        if payload:
            body.update(payload)
        return await self._rec.transition(
            execution,
            S.VALIDATION_FAILED,
            EventType.VALIDATION_FAILED,
            body,
            reason=reason,
            error=info,
        )

    async def _drive(
        self,
        execution: Execution,
        binding: WorkBinding,
        validated: BaseModel,
        decision: PolicyDecision,
        *,
        first_changes: Mapping[str, object] | None = None,
        already_running: bool = False,
    ) -> Execution:
        """Run from ``READY`` to a terminal or waiting state.

        ``already_running`` skips the start gate and the transition into ``RUNNING``.
        The execution is already there because a previous process stopped after that
        transition and left no in-flight capability call.
        """
        if not already_running:
            start_gate = decision.gate_for(ApprovalGate.START)
            if start_gate is not None:
                start_digest = self._rec.action_digest(
                    execution, ApprovalGate.START, START_ACTION_ID, None, validated
                )
                if not await self._rec.check_gate(
                    execution, start_gate, START_ACTION_ID, start_digest, validated
                ):
                    return await self._rec.transition(
                        execution,
                        S.WAITING_APPROVAL,
                        EventType.EXECUTION_SUSPENDED,
                        {"gate": ApprovalGate.START.value},
                        reason="awaiting_start_approval",
                        extra_changes=first_changes,
                    )

            execution = await self._rec.transition(
                execution,
                S.RUNNING,
                EventType.EXECUTION_STARTED,
                {},
                extra_changes=first_changes,
            )
        state = RunState()
        invoker = ActionInvoker(self._rec, execution, decision, state)
        context = RunContext(
            execution_id=execution.execution_id,
            work_id=execution.work_id,
            work_version=execution.work_version,
            actor_id=execution.actor_id,
            tenant_id=execution.tenant_id,
            granted_capabilities=decision.granted_capabilities,
            invoke=invoker,
            new_evidence_id=uuid4,
            record=invoker.record,
            capability_specs=self._rec.capabilities.specs,
        )
        output: object = None
        failure: BaseException | None = None
        failure_reason = "executor_error"
        limit = decision.execution_limits.timeout
        timeout_cm = asyncio.timeout(limit.total_seconds() if limit else None)
        try:
            async with timeout_cm:
                output = await _execute(binding, validated, context)
        except ExecutionSuspended:
            state.suspended = True
        except TimeoutError as error:
            failure = error
            failure_reason = "timeout" if timeout_cm.expired() else "executor_error"
        except asyncio.CancelledError as error:
            await self._rec.persist_executor_evidence(execution, context)
            await self._rec.fail(
                execution,
                error,
                "cancelled_in_flight",
                reconcile=state.reconcile or state.side_effect_in_flight,
            )
            raise
        except Exception as error:  # noqa: BLE001 - every executor error fails the execution
            failure = error
        await self._rec.persist_executor_evidence(execution, context)

        if state.violation is not None:
            return await self._rec.fail(
                execution, state.violation, state.violation_reason, reconcile=state.reconcile
            )
        if state.suspended and not state.reconcile:
            return await self._rec.transition(
                execution,
                S.WAITING_APPROVAL,
                EventType.EXECUTION_SUSPENDED,
                {"gate": ApprovalGate.ACTION.value},
                reason="awaiting_action_approval",
            )
        if failure is not None:
            if timeout_cm.expired() and failure_reason == "executor_error":
                failure_reason = "timeout"
            return await self._rec.fail(
                execution,
                failure,
                failure_reason,
                reconcile=state.reconcile or state.side_effect_in_flight,
            )
        if state.reconcile:
            msg = "an action has an uncertain outcome; reconciliation required"
            return await self._rec.fail(
                execution,
                UncertainOutcomeError(msg, execution_id=execution.execution_id),
                "uncertain_outcome",
                reconcile=True,
            )
        return await self._validate(execution, binding, validated, decision, output)

    async def _validate(
        self,
        execution: Execution,
        binding: WorkBinding,
        validated: BaseModel,
        decision: PolicyDecision,
        output: object,
    ) -> Execution:
        execution = await self._rec.transition(
            execution, S.VALIDATING, EventType.VALIDATION_STARTED, {}
        )
        return await self._finish_validation(execution, binding, validated, decision, output)

    async def _finish_validation(
        self,
        execution: Execution,
        binding: WorkBinding,
        validated: BaseModel,
        decision: PolicyDecision,
        output: object,
    ) -> Execution:
        """Run validators and finish an execution that is already ``VALIDATING``.

        Used for the first validation and for recovery. Recovery must not transition
        into ``VALIDATING`` again: that edge does not exist.
        """
        produced_at = self._rec.now()
        output_model, schema_result = validate_output_schema(output, binding.work.output_schema)
        results = [schema_result]
        limit = decision.execution_limits.timeout
        deadline = (
            asyncio.get_running_loop().time() + limit.total_seconds() if limit is not None else None
        )
        if output_model is not None:
            context = ValidatorContext(
                execution_id=execution.execution_id,
                work_id=execution.work_id,
                work_version=execution.work_version,
                input_data=validated,
                invoke=make_validation_invoke(self._rec, execution, decision),
            )
            for validator in binding.validators:
                results.append(await _run_validator(validator, output_model, context, deadline))

        report_id = await self._rec.add_evidence(
            execution.execution_id,
            EvidenceType.VALIDATION_REPORT,
            source="runner",
            content_digest=digest([r.model_dump(mode="json") for r in results]),
            metadata={
                "validators": [r.validator_id for r in results],
                "failed": [r.validator_id for r in results if not r.passed],
            },
        )
        results = [
            r.model_copy(update={"evidence_ids": (*r.evidence_ids, report_id)}) for r in results
        ]
        failed_ids: list[JsonValue] = [r.validator_id for r in results if not r.passed]

        if output_model is None:
            return await self._rec.transition(
                execution,
                S.VALIDATION_FAILED,
                EventType.VALIDATION_FAILED,
                {"verified": False, "failed_validators": failed_ids},
                reason="output_schema_invalid",
            )

        verified = all(r.passed for r in results if r.required)
        outcome = Outcome(
            execution_id=execution.execution_id,
            output=output_model,
            verified=verified,
            validation_results=tuple(results),
            evidence_ids=(report_id,),
            produced_at=produced_at,
        )
        if not verified:
            return await self._rec.transition(
                execution,
                S.VALIDATION_FAILED,
                EventType.VALIDATION_FAILED,
                {"verified": False, "failed_validators": failed_ids},
                reason="validation_failed",
                outcome=outcome,
            )

        outcome_gate = decision.gate_for(ApprovalGate.OUTCOME)
        present = {
            e.evidence_type for e in await self._rec.storage.evidence.list(execution.execution_id)
        }
        missing = set(decision.evidence_requirements) - present
        if outcome_gate is not None:
            missing.discard(EvidenceType.APPROVAL_DECISION)
        if missing:
            names = ",".join(sorted(m.value for m in missing))
            return await self._rec.transition(
                execution,
                S.VALIDATION_FAILED,
                EventType.VALIDATION_FAILED,
                {
                    "verified": True,
                    "missing_evidence": _json_list(sorted(m.value for m in missing)),
                },
                reason=f"evidence_missing:{names}",
                outcome=outcome,
            )

        if outcome_gate is not None:
            try:
                outcome_digest = self._rec.action_digest(
                    execution, ApprovalGate.OUTCOME, OUTCOME_ACTION_ID, None, output_model
                )
            except TypeError as error:
                _logger.warning("output cannot be digested for review", exc_info=error)
                return await self._rec.transition(
                    execution,
                    S.VALIDATION_FAILED,
                    EventType.VALIDATION_FAILED,
                    {"verified": True, "failed_validators": []},
                    reason="output_not_canonical",
                    outcome=outcome,
                )
            await self._rec.check_gate(
                execution, outcome_gate, OUTCOME_ACTION_ID, outcome_digest, output_model
            )
            return await self._rec.transition(
                execution,
                S.WAITING_REVIEW,
                EventType.REVIEW_REQUESTED,
                {"verified": True},
                reason="awaiting_outcome_review",
                outcome=outcome,
            )

        await self._rec.emit(execution, EventType.VALIDATION_PASSED, {"verified": True})
        accepted = outcome.accepted(self._rec.now())
        return await self._rec.transition(
            execution, S.COMPLETED, EventType.EXECUTION_COMPLETED, {}, outcome=accepted
        )

    async def _reserve(
        self, scope: IdempotencyScope, fingerprint: str, execution_id: UUID
    ) -> Execution | None:
        """Reserve ``scope`` for ``execution_id``; return the owner's execution otherwise."""
        record = await self._rec.storage.idempotency.reserve(
            IdempotencyRecord(scope=scope, input_fingerprint=fingerprint, execution_id=execution_id)
        )
        if record.execution_id == execution_id:
            return None
        if record.input_fingerprint != fingerprint:
            msg = (
                f"idempotency key {scope.idempotency_key!r} was already used "
                f"with a different input for {scope.work_id}@{scope.work_version}"
            )
            raise IdempotencyConflictError(msg, execution_id=record.execution_id)
        deadline = asyncio.get_running_loop().time() + self._idempotency_wait.total_seconds()
        while True:
            existing = await self._rec.storage.executions.get(record.execution_id)
            if existing is not None:
                return existing
            if asyncio.get_running_loop().time() >= deadline:
                msg = "the execution owning this idempotency key is still being created"
                raise StorageError(msg, execution_id=record.execution_id)
            await asyncio.sleep(0.005)


# ---------------------------------------------------------------------- helpers


async def _release_reservation(
    storage: Storage, scope: IdempotencyScope, execution_id: UUID
) -> None:
    """Drop a reservation whose execution was never stored. Keep the original error."""
    try:
        await storage.idempotency.release(scope, execution_id=execution_id)
    except Exception:
        _logger.warning(
            "could not release idempotency reservation",
            extra={"execution.id": str(execution_id)},
            exc_info=True,
        )


async def _execute(binding: WorkBinding, validated: BaseModel, context: RunContext) -> object:
    """Run the executor, normalizing exception groups from executors that use task groups.

    ``KeyboardInterrupt`` and ``SystemExit`` propagate. A group that contains only an
    approval suspension, or a suspension plus cancellation of its siblings, becomes
    the suspension. A group of only cancellation becomes ``CancelledError``. A group
    of ordinary errors is re-raised as is. A group that mixes a suspension with any
    other error fails the execution, so the other error is not discarded.
    """
    try:
        return await binding.executor.execute(validated, context)
    except BaseExceptionGroup as group:
        if group.subgroup((KeyboardInterrupt, SystemExit)) is not None:
            raise
        if _other_errors(group):
            if isinstance(group, Exception):
                raise
            msg = "the executor's task group was interrupted"
            raise ExecutionFailedError(msg) from group
        if group.subgroup(ExecutionSuspended) is not None:
            raise ExecutionSuspended from group
        raise asyncio.CancelledError() from group


def _other_errors(group: BaseExceptionGroup[BaseException]) -> list[BaseException]:
    """Exceptions in ``group`` other than an approval suspension or a cancellation.

    Nested groups are flattened, matching ``BaseExceptionGroup.exclude``.
    """
    kept: list[BaseException] = []
    members = cast("tuple[BaseException, ...]", group.exceptions)
    for exc in members:
        if isinstance(exc, (ExecutionSuspended, asyncio.CancelledError)):
            continue
        if isinstance(exc, BaseExceptionGroup):
            nested = cast("BaseExceptionGroup[BaseException]", exc)
            kept.extend(_other_errors(nested))
            continue
        kept.append(exc)
    return kept


def _check_operator(actor: TrustedActor, execution: Execution, grant: str, operation: str) -> None:
    """Allow the execution's own actor, or a same-tenant actor holding ``grant``."""
    same_tenant = actor.tenant_id == execution.tenant_id
    if same_tenant and (actor.actor_id == execution.actor_id or actor.has_grant(grant)):
        return
    reasons = (f"{operation}_not_allowed",)
    msg = f"actor {actor.actor_id!r} may not {operation} execution {execution.execution_id}"
    raise PolicyDeniedError(msg, execution_id=execution.execution_id, reasons=reasons)


def _ensure_no_running_loop(name: str) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    msg = f"{name}() cannot be called from a running event loop; await the async method instead"
    raise RuntimeError(msg)


def _validate_input(
    binding: WorkBinding, input_data: BaseModel | Mapping[str, object]
) -> BaseModel:
    schema = binding.work.input_schema
    data: object = (
        input_data.model_dump(mode="python", warnings=False)
        if isinstance(input_data, BaseModel)
        else input_data
    )
    try:
        return schema.model_validate(data)
    except ValidationError as error:
        msg = f"input does not match {schema.__name__}: {describe_validation_error(error)}"
        raise InputValidationError(msg) from error


def _fingerprint(validated: BaseModel) -> str:
    try:
        return digest(validated)
    except TypeError as error:
        msg = f"input cannot be fingerprinted ({error}); use Decimal or int instead of float"
        raise InputValidationError(msg) from error


def _scope(
    actor: TrustedActor, work_id: str, version: str, idempotency_key: str | None
) -> IdempotencyScope | None:
    if idempotency_key is None:
        return None
    try:
        return IdempotencyScope(
            tenant_id=actor.tenant_id,
            work_id=work_id,
            work_version=version,
            idempotency_key=idempotency_key,
        )
    except ValidationError as error:
        msg = "idempotency_key must be a non-empty string of at most 256 characters"
        raise InputValidationError(msg) from error


async def _run_validator(
    validator: Validator,
    output: BaseModel,
    context: ValidatorContext,
    deadline: float | None,
) -> ValidationResult:
    timeout_cm = asyncio.timeout_at(deadline)
    try:
        async with timeout_cm:
            result = await validator.validate(output, context)
    except Exception as error:  # a raising validator is a failed check
        if timeout_cm.expired():
            message = "validator timed out (execution_limits.timeout)"
        else:
            # The exception text may quote output or input values; keep it in the logs only.
            _logger.warning(
                "validator raised",
                extra={"validator.id": validator.validator_id},
                exc_info=error,
            )
            message = f"validator raised {type(error).__name__}"
        return ValidationResult(
            validator_id=validator.validator_id,
            passed=False,
            severity=Severity.ERROR,
            required=validator.required,
            message=message,
        )
    if not isinstance(result, ValidationResult):  # pyright: ignore[reportUnnecessaryIsInstance]
        return ValidationResult(
            validator_id=validator.validator_id,
            passed=False,
            severity=Severity.ERROR,
            required=validator.required,
            message=f"validator returned {type(result).__name__}, expected ValidationResult",
        )
    return result.model_copy(
        update={"validator_id": validator.validator_id, "required": validator.required}
    )


def _json_list(values: Iterable[str]) -> list[JsonValue]:
    return list(values)
