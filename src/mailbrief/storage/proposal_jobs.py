"""One bounded, generation-specific derivation job in the saved digest transaction."""

from datetime import date
from hashlib import sha256
from typing import Literal

from pydantic import Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import MessageAnalysis
from mailbrief.domain.common import DomainModel
from mailbrief.domain.messages import NormalizedMessage, ProviderKind
from mailbrief.infra.tasks import OperationStopped
from mailbrief.storage.database import sorted_batches
from mailbrief.storage.proposals import ProposalBasis, ProposalRepository
from mailbrief.storage.repositories import AnalysisRepository, DigestRepository, MessageRepository
from mailbrief.storage.tables import AccountTable, DigestTable, MessageTable

_STALE = "Saved proposal support has changed. Review the messages again."
_RETRYABLE = ("pending", "failed")


class StaleBasisError(ValueError):
    def __init__(self) -> None:
        super().__init__(_STALE)


class _Output(DomainModel):
    message_id: int
    analysis_id: int
    version: int
    fingerprint: str


class _Manifest(DomainModel):
    version: Literal[1] = 1
    basis: ProposalBasis
    outputs: tuple[_Output, ...]
    attempts: int = Field(default=0, ge=0)
    failure: Literal["stale", "interrupted"] | None = None


type SavedInput = tuple[NormalizedMessage, MessageAnalysis, int, int, int]


def _fingerprint(analysis: MessageAnalysis) -> str:
    payload = analysis.model_dump_json(exclude={"suggestions", "message_key"})
    return sha256(payload.encode()).hexdigest()


class ProposalJobs:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._digests = DigestRepository(session)

    async def selection_revisions(self, account_id: int, message_ids: set[str]) -> dict[int, int]:
        """Record the current selections before inference, including cached replies."""
        revisions: dict[int, int] = {}
        for chunk in sorted_batches(message_ids):
            rows = await self._session.execute(
                select(MessageTable.id, MessageTable.selection_revision).where(
                    MessageTable.account_id == account_id,
                    MessageTable.provider_message_id.in_(chunk),
                )
            )
            revisions.update(rows.tuples().all())
        return revisions

    async def enqueue(
        self, digest: DigestTable, basis: ProposalBasis, planned: dict[int, MessageAnalysis]
    ) -> None:
        """Run after digest membership is written and before its commit."""
        if digest.account_id != basis.account_id:
            raise StaleBasisError
        outputs = []
        included_threads = set()
        for _, message, analysis in await self._digests.get_digest_items(digest.id):
            if (
                analysis is None
                or message.account_id != basis.account_id
                or analysis.message_id != message.id
            ):
                raise StaleBasisError
            # Membership has acquired the writer lock. Allow either an untouched
            # cache hit or the single fresh output written since capture. A newer
            # publication or a different analysis must win even across digest dates.
            before = basis.selection_revisions.get(message.id)
            fingerprint = _fingerprint(planned[analysis.id])
            if before is None or (
                message.selection_revision != before
                and (
                    message.selection_revision != before + 1
                    or message.proposal_generation is not None
                    or message.latest_analysis_id != analysis.id
                    or _fingerprint(AnalysisRepository.to_domain(analysis, "saved")) != fingerprint
                )
            ):
                raise OperationStopped
            message.latest_analysis_id = analysis.id
            message.proposal_generation = basis.generation
            message.selection_revision += 1
            if message.conversation_id:
                included_threads.add(message.conversation_id)
            outputs.append(
                _Output(
                    message_id=message.id,
                    analysis_id=analysis.id,
                    version=analysis.output_version,
                    fingerprint=fingerprint,
                )
            )
        # Reuse of a different cached input bypasses upsert_analysis entirely.
        await ProposalRepository(self._session).reconcile_outputs(
            {
                stamp.message_id: (stamp.analysis_id, stamp.version, planned[stamp.analysis_id])
                for stamp in outputs
            }
        )
        digest.generation = basis.generation
        digest.derivation_state = "pending"
        # A skipped shortlist item cannot veto the saved replies. Keep the
        # pre-inference snapshots of the included threads, including failed ones.
        basis = basis.model_copy(
            update={"threads": {k: v for k, v in basis.threads.items() if k in included_threads}}
        )
        digest.derivation_json = _Manifest(basis=basis, outputs=tuple(outputs)).model_dump(
            mode="json"
        )

    async def pending(
        self, account_id: int, day: date | None, generation: str | None
    ) -> list[tuple[int, str]]:
        stmt = select(DigestTable.id, DigestTable.generation).where(
            DigestTable.account_id == account_id,
            DigestTable.derivation_state.in_(_RETRYABLE),
        )
        if day is not None:
            stmt = stmt.where(DigestTable.local_date == day)
        if generation is not None:
            stmt = stmt.where(DigestTable.generation == generation)
        result = await self._session.execute(stmt.order_by(DigestTable.local_date.desc()))
        return [(key, saved) for key, saved in result if saved is not None]

    async def claim(self, key: int, generation: str) -> DigestTable | None:
        """Acquire the SQLite writer lock. 'running' is never committed."""
        digest: DigestTable | None = await self._session.scalar(
            update(DigestTable)
            .where(
                DigestTable.id == key,
                DigestTable.generation == generation,
                DigestTable.derivation_state.in_(_RETRYABLE),
            )
            .values(derivation_state="running")
            .returning(DigestTable)
            .execution_options(populate_existing=True)
        )

        return digest

    async def recover(self, account: AccountTable, digest: DigestTable) -> list[SavedInput]:
        manifest = _Manifest.model_validate(digest.derivation_json)
        basis = manifest.basis
        current = await ProposalRepository(self._session).capture(account, set(basis.threads))
        if (
            basis.generation != digest.generation
            or current.model_copy(update={"generation": basis.generation}) != basis
            or digest.account_id != account.id
            or not all(state.complete for state in basis.threads.values())
        ):
            raise StaleBasisError
        rows = await self._digests.get_digest_items(digest.id)
        if len(rows) != len(manifest.outputs):
            raise StaleBasisError
        messages = []
        for (_, message, analysis), stamp in zip(rows, manifest.outputs, strict=True):
            if (
                analysis is None
                or message.account_id != account.id
                or message.proposal_generation != basis.generation
                or message.latest_analysis_id != stamp.analysis_id
                or message.id != stamp.message_id
                or analysis.message_id != stamp.message_id
                or analysis.id != stamp.analysis_id
                or analysis.output_version != stamp.version
            ):
                raise StaleBasisError
            validated = AnalysisRepository.to_domain(analysis, message_key="saved")
            if _fingerprint(validated) != stamp.fingerprint:
                raise StaleBasisError
            mail = MessageRepository.to_domain(
                message, account.provider_account_id, ProviderKind(account.provider)
            )
            if mail.conversation_id and mail.conversation_id not in basis.threads:
                raise StaleBasisError
            messages.append((mail, validated, message.id, analysis.id, analysis.output_version))
        digest.derivation_state = "complete"
        digest.derivation_json = {"version": 1, "attempts": manifest.attempts + 1}
        return messages

    async def failed(self, key: int, generation: str, *, stale: bool) -> None:
        """After rollback, mark only the generation that failed. Crash leaves it pending."""
        digest = await self.claim(key, generation)
        if digest is not None:
            data = digest.derivation_json or {}
            attempts = data.get("attempts")
            digest.derivation_state = "failed"
            digest.derivation_json = {
                **data,
                "attempts": (attempts if isinstance(attempts, int) else 0) + 1,
                "failure": "stale" if stale else "interrupted",
            }
