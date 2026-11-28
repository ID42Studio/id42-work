"""Check an operator result the way replay will consume it, without writing.

Replay returns the journaled capability result from ``context.invoke``. The executor
then maps that value into the work output. An applied decision is refused unless that
same path succeeds against the supplied result.
"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable, Mapping
from typing import cast
from uuid import uuid4

from pydantic import BaseModel, JsonValue, ValidationError

from id42_work.canonical import digest
from id42_work.context import ComputeFn, ExecutionSuspended, RunContext
from id42_work.error_info import describe_validation_error
from id42_work.exceptions import ReconciliationError, WorkRegistrationError
from id42_work.execution import Execution
from id42_work.identifiers import RECORD_CAPABILITY
from id42_work.journal import JournalEntry, JournalStatus
from id42_work.outcomes.validators import validate_output_schema
from id42_work.policy.registry import CapabilityRegistry
from id42_work.registry import WorkRegistry
from id42_work.storage.protocols import Storage


async def require_replayable_result(
    *,
    registry: WorkRegistry,
    capabilities: CapabilityRegistry,
    storage: Storage,
    execution: Execution,
    entry: JournalEntry,
    result: JsonValue,
) -> None:
    """Refuse a result replay would not turn into the work output.

    When the capability declares a result model, the value is checked against it
    first. The executor then runs with this result in place of the uncertain call
    and with every other completed call replayed from the journal. Nothing is
    written: the provider is not called, evidence stays in memory, and the journal
    is not updated. The value the executor returns must match the work output model.
    """
    try:
        binding = registry.get(execution.work_id, execution.work_version)
    except WorkRegistrationError as exc:
        msg = f"work {execution.work_id}@{execution.work_version} is not registered"
        raise ReconciliationError(msg, execution_id=execution.execution_id) from exc
    _require_result_model(capabilities, execution, entry, result)
    validated = await storage.inputs.get(execution.input_reference)
    if validated is None:
        msg = f"input of execution {execution.execution_id} is not available"
        raise ReconciliationError(msg, execution_id=execution.execution_id)
    journal = await storage.executions.list_journal(execution.execution_id)
    replay = _JournalReplay(execution, journal, entry.action_id, result)
    context = RunContext(
        execution_id=execution.execution_id,
        work_id=execution.work_id,
        work_version=execution.work_version,
        actor_id=execution.actor_id,
        tenant_id=execution.tenant_id,
        granted_capabilities=execution.granted_capabilities,
        invoke=replay,
        new_evidence_id=uuid4,
        record=replay.record,
        capability_specs=capabilities.specs,
    )
    output = await _run_executor(binding.executor.execute, validated, context, execution)
    produced, schema_result = validate_output_schema(output, binding.work.output_schema)
    if produced is None:
        msg = (
            f"applied result does not produce a {binding.work.output_schema.__name__}: "
            f"{schema_result.message}"
        )
        raise ReconciliationError(msg, execution_id=execution.execution_id)


def _require_result_model(
    capabilities: CapabilityRegistry,
    execution: Execution,
    entry: JournalEntry,
    result: JsonValue,
) -> None:
    """Validate ``result`` against the capability result model, when one is declared."""
    spec = capabilities.spec(entry.capability)
    model = None if spec is None else spec.result_model
    if model is None:
        return
    try:
        model.model_validate(result)
    except ValidationError as exc:
        summary = describe_validation_error(exc)
        msg = f"applied result does not match {model.__name__}: {summary}"
        raise ReconciliationError(msg, execution_id=execution.execution_id) from exc


class _JournalReplay:
    """Return journaled results. Never calls a provider and never writes."""

    def __init__(
        self,
        execution: Execution,
        journal: tuple[JournalEntry, ...] | list[JournalEntry],
        action_id: str,
        result: JsonValue,
    ) -> None:
        self._execution = execution
        self._entries = {item.action_id: item for item in journal}
        self._action_id = action_id
        self._result = result
        self._used: set[str] = set()

    async def __call__(
        self, capability: str, action_id: str, params: Mapping[str, object]
    ) -> JsonValue:
        self._claim(action_id)
        try:
            params_digest = digest(params)
        except TypeError as exc:
            msg = f"params of action {action_id!r} cannot be canonicalized: {exc}"
            raise self._refuse(msg) from exc
        entry = self._entries.get(action_id)
        if entry is None:
            msg = f"action {action_id!r} is not journaled; the preview will not perform it"
            raise self._refuse(msg)
        if entry.capability != capability or entry.params_digest != params_digest:
            msg = f"replayed action {action_id!r} differs from the journal"
            raise self._refuse(msg)
        if action_id == self._action_id:
            return copy.deepcopy(self._result)
        if entry.status is JournalStatus.SUCCEEDED:
            return copy.deepcopy(entry.result)
        msg = f"action {action_id!r} is {entry.status.value}; the preview will not perform it"
        raise self._refuse(msg)

    async def record(self, action_id: str, fingerprint: object, compute: ComputeFn) -> JsonValue:
        """Replay a stored record. ``compute`` is never called."""
        del compute
        self._claim(action_id)
        try:
            fingerprint_digest = digest(fingerprint, floats="repr")
        except TypeError as exc:
            msg = f"fingerprint of record {action_id!r} cannot be canonicalized: {exc}"
            raise self._refuse(msg) from exc
        entry = self._entries.get(action_id)
        same = (
            entry is not None
            and entry.capability == RECORD_CAPABILITY
            and entry.params_digest == fingerprint_digest
        )
        if entry is None or not same:
            msg = f"record {action_id!r} cannot be replayed; the preview will not compute it"
            raise self._refuse(msg)
        if entry.status is JournalStatus.SUCCEEDED:
            return copy.deepcopy(entry.result)
        msg = f"record {action_id!r} is {entry.status.value}; the preview will not compute it"
        raise self._refuse(msg)

    def _claim(self, action_id: str) -> None:
        if action_id in self._used:
            msg = f"action_id {action_id!r} was already used in this run"
            raise self._refuse(msg)
        self._used.add(action_id)

    def _refuse(self, message: str) -> ReconciliationError:
        return ReconciliationError(message, execution_id=self._execution.execution_id)


async def _run_executor(
    execute: Callable[[BaseModel, RunContext], Awaitable[object]],
    validated: BaseModel,
    context: RunContext,
    execution: Execution,
) -> object:
    """Run ``execute`` and turn a mapping failure into ``ReconciliationError``.

    ``ReconciliationError`` raised by the replay context propagates unchanged.
    ``KeyboardInterrupt`` and ``SystemExit`` propagate. The message names the
    exception and its text, not the operator's result.
    """
    try:
        return await execute(validated, context)
    except ReconciliationError:
        raise
    except ExecutionSuspended:
        msg = "applied result cannot be replayed: the executor suspended"
        raise ReconciliationError(msg, execution_id=execution.execution_id) from None
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseExceptionGroup as exc:
        if exc.subgroup((KeyboardInterrupt, SystemExit)) is not None:
            raise
        msg = f"applied result cannot be replayed: {_failure_text(exc)}"
        raise ReconciliationError(msg, execution_id=execution.execution_id) from exc
    except Exception as exc:
        msg = f"applied result cannot be replayed: {_failure_text(exc)}"
        raise ReconciliationError(msg, execution_id=execution.execution_id) from exc


def _failure_text(exc: BaseException) -> str:
    """Name an exception without echoing a Pydantic input value."""
    if isinstance(exc, ValidationError):
        return f"{type(exc).__name__}: {describe_validation_error(exc)}"
    if isinstance(exc, BaseExceptionGroup):
        grouped = cast("BaseExceptionGroup[BaseException]", exc)
        return "; ".join(_failure_text(child) for child in grouped.exceptions)
    return f"{type(exc).__name__}: {exc}"
