"""Owner decisions use Forewit's existing revision and evidence checks."""

from contextlib import nullcontext
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import FollowUpKind
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.tables import ActionTable

from .profile import NOW, DemoProfile, Refused, atomic
from .schema import (
    MAX_ATTEMPTS,
    Approval,
    Command,
    Decision,
    Envelope,
    LocalTargets,
    Outbox,
    Patch,
    Preview,
    Replay,
    ReviewPage,
    Undo,
)
from .telemetry import span


async def _previews(session: AsyncSession, profile: DemoProfile) -> list[Preview]:
    if profile.read_only:
        return []
    pending = await ProposalService(session).pending()
    if not pending:
        return []
    changes = []
    # Until the compensating receipt arrives a new forward change could overtake it.
    unsettled = await session.scalars(
        select(Command.approval)
        .join(Outbox)
        .where(
            Command.generation == profile.generation,
            Outbox.compensation.is_(True),
            Outbox.state != "delivered",
        )
    )
    blocked = {Approval.model_validate_json(row).preview.proposal for row in unsettled}
    rows = await session.execute(
        select(
            ActionTable.public_id,
            ActionTable.status,
            ActionTable.deadline_date,
            ActionTable.target_date,
            ActionTable.suggested_target_date,
        ).where(ActionTable.public_id.in_(profile.tasks.values()))
    )
    fields = {
        key: (status, deadline, target, suggestion)
        for key, status, deadline, target, suggestion in rows
    }
    for proposal in pending:
        if proposal.id in blocked:
            continue
        task = proposal.action_public_id
        status, deadline, target, prior_suggestion = fields[task]
        targets = None
        if task == profile.tasks["budget"] and proposal.kind is FollowUpKind.NEW_DEADLINE:
            new_suggestion = proposal.suggested_target_date
            targets = LocalTargets(
                before=target,
                after=new_suggestion if target == prior_suggestion else target,
                suggested_before=prior_suggestion,
                suggested_after=new_suggestion,
            )
            patch = Patch(
                task="budget",
                field="deadline",
                before=str(deadline),
                after=str(proposal.deadline_date),
                revision=proposal.action_revision,
            )
        elif task == profile.tasks["slides"] and proposal.kind is FollowUpKind.CANCELLED:
            patch = Patch(
                task="slides",
                field="status",
                before=status,
                after="completed",
                revision=proposal.action_revision,
            )
        else:
            raise Refused("Only fixture changes can be shared.")
        changes.append(
            Preview(
                generation=UUID(profile.generation),
                proposal=proposal.id,
                title=proposal.action_title,
                patch=patch,
                local_targets=targets,
                destination="synthetic-tracker",
            )
        )
    return changes


async def review(profile: DemoProfile) -> list[Preview]:
    async with profile.database.session() as session:
        return await _previews(session, profile)


def _enqueue(session: AsyncSession, command: Command, patch: Patch) -> None:
    event = Envelope(
        event_id=uuid4(),
        destination="synthetic-tracker",
        patch=patch,
        applied_revision=patch.revision + 1,
    )
    session.add(
        Outbox(
            event_id=str(event.event_id),
            command_id=command.command_id,
            generation=command.generation,
            payload=event.model_dump_json(),
            compensation=command.undone,
        )
    )


def _decision(command: Command, event: Outbox | None, *, read_only: bool = False) -> Decision:
    approved = Approval.model_validate_json(command.approval)
    if approved.share != bool(event):
        raise Refused("Incomplete delivery record.")
    state = event.state if event else "local"
    can_undo = not read_only and not command.undone and state in {"queued", "local", "delivered"}
    return Decision(
        command_id=approved.command_id,
        preview=approved.preview,
        state=state,
        attempts=event.attempts if event else 0,
        event_id=UUID(event.event_id) if event else None,
        revision=command.revision,
        compensation=approved.preview.patch.inverse(command.revision)
        if can_undo and state == "delivered"
        else None,
        undone=command.undone,
        can_undo=can_undo,
        can_replay=bool(
            not read_only and event and state == "review" and event.last_error != "conflict"
        ),
    )


async def _current_decision(session: AsyncSession, command: Command) -> Decision:
    event = await session.scalar(
        select(Outbox)
        .where(Outbox.command_id == command.command_id)
        .order_by(Outbox.compensation.desc())
        .limit(1)
    )
    return _decision(command, event)


async def _history(session: AsyncSession, profile: DemoProfile) -> list[Decision]:
    # Once reversed, show the reversal or the canceled original, never both.
    query = (
        select(Command, Outbox)
        .outerjoin(Outbox)
        .where(
            or_(
                Outbox.event_id.is_(None),
                Outbox.compensation == Command.undone,
                Outbox.state == "canceled",
            )
        )
        .order_by(Command.sequence.desc())
    )
    if not profile.read_only:
        query = query.where(Command.generation == profile.generation)
    active = or_(
        Command.undone.is_(False),
        Outbox.state.is_not(None) & Outbox.state.not_in(("delivered", "canceled")),
    )
    result = []
    for part in (query.where(active), query.where(~active).limit(30)):
        for command, event in await session.execute(part):
            result.append(_decision(command, event, read_only=profile.read_only))
    return result


async def deliveries(profile: DemoProfile) -> list[Decision]:
    async with profile.database.session() as session:
        return await _history(session, profile)


async def snapshot(profile: DemoProfile) -> ReviewPage:
    async with profile.database.session() as session:
        await (await session.connection()).exec_driver_sql("BEGIN")
        return ReviewPage(
            read_only=profile.read_only,
            offers=await _previews(session, profile),
            history=await _history(session, profile),
        )


def _check_generation(profile: DemoProfile, value: UUID) -> None:
    if str(value) != profile.generation:
        raise Refused("Reload the current profile.")


async def apply(profile: DemoProfile, approval: Approval) -> Decision:
    with span("approval") as trace, span("outbox") if approval.share else nullcontext():
        _check_generation(profile, approval.preview.generation)
        async with atomic(profile) as session:
            key = str(approval.command_id)
            existing = await session.scalar(select(Command).where(Command.command_id == key))
            if existing is not None:
                if Approval.model_validate_json(existing.approval) != approval:
                    raise Refused("Command already used for another decision.")
                trace.outcome("duplicate")
                return await _current_decision(session, existing)
            preview = approval.preview
            with span("validation"):
                if preview not in await _previews(session, profile):
                    raise Refused("This approval is stale. Review the current change.")
            action = await ProposalService(session, clock=lambda: NOW).apply(
                preview.proposal, preview.patch.revision
            )
            value = (
                str(action.deadline_date)
                if preview.patch.field == "deadline"
                else action.status.value
            )
            targets = preview.local_targets
            if (
                value != preview.patch.after
                or action.revision != preview.patch.revision + 1
                or (
                    targets
                    and (action.target_date, action.suggested_target_date)
                    != (targets.after, targets.suggested_after)
                )
            ):
                raise Refused("Applied change did not match approval.")
            command = Command(
                command_id=key,
                generation=profile.generation,
                approval=approval.model_dump_json(),
                revision=action.revision,
                undone=False,
            )
            session.add(command)
            await session.flush()
            if approval.share:
                _enqueue(session, command, preview.patch)
            return await _current_decision(session, command)


async def undo(profile: DemoProfile, request: Undo) -> Decision:
    _check_generation(profile, request.generation)
    async with atomic(profile) as session:
        command = await session.scalar(
            select(Command).where(Command.command_id == str(request.command_id))
        )
        if command is None or command.generation != profile.generation:
            raise Refused("Unknown decision.")
        decision = await _current_decision(session, command)
        if command.undone:
            return decision
        if not decision.can_undo:
            raise Refused("Delivery may have occurred. Reconcile the receipt before Undo.")
        if decision.compensation != request.compensation:
            raise Refused("Approve the exact compensating change separately.")
        if decision.state == "queued":
            event = await session.get(Outbox, str(decision.event_id))
            if event is None or event.attempts != 0:
                raise Refused("Reconcile delivery first.")
            event.state = "canceled"
        await ProposalService(session, clock=lambda: NOW).undo_apply(
            decision.preview.proposal, command.revision
        )
        command.undone = True
        if request.compensation is not None:
            _enqueue(session, command, request.compensation)
        return await _current_decision(session, command)


async def replay(profile: DemoProfile, request: Replay) -> None:
    _check_generation(profile, request.generation)
    async with atomic(profile) as session:
        event = await session.get(Outbox, str(request.event_id))
        if (
            event is None
            or event.generation != profile.generation
            or event.state != "review"
            or event.last_error == "conflict"
            or event.attempts != request.attempts
            or event.attempts != event.attempt_limit
        ):
            raise Refused("Only a failed, retryable delivery can be replayed.")
        # Never reset an attempted event to queued. Its previous effect is uncertain.
        event.attempt_limit += MAX_ATTEMPTS
        event.state, event.due = "unknown", 0
