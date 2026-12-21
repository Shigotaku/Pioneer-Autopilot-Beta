"""Lightweight Agent Chat Port with a mandatory consensus gate for EVERY agent.

Hierarchy:
  - HealthAgent (top-of-stack orchestrator): issues top-level directives and curated details.
  - Lower agents (builder, scout, defender): the required voters.

Rule: NO agent, including HealthAgent, can post directly to the channel. Every outgoing
message (status notes, warnings, alerts, retreats, directives) must be submitted with
propose(); it is emitted to the channel only after every required voter (builder, scout,
defender) has approved it via approve(). A direct post() call is itself treated as a
proposal and never emits a message.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

LOWER_AGENTS: frozenset[str] = frozenset({"builder", "scout", "defender"})


@dataclass(frozen=True)
class AgentMessage:
    id: int
    sender: str  # "health" | "consensus" | "builder" | "scout" | "defender"
    text: str
    kind: str = "info"  # "info" | "possible" | "not_possible" | "alert" | "retreat" | "directive"
    timestamp: float = 0.0
    approvers: tuple[str, ...] = ()
    proposal_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sender": self.sender,
            "text": self.text,
            "kind": self.kind,
            "timestamp": self.timestamp,
            "approvers": list(self.approvers),
            "proposal_id": self.proposal_id,
        }


@dataclass
class ConsensusProposal:
    proposal_id: int
    proposer: str
    text: str
    kind: str = "info"
    approvals: set[str] = field(default_factory=set)
    rejected_by: str | None = None
    reject_reason: str = ""
    posted_message_id: int | None = None


@dataclass
class ChatPort:
    """Bounded ring-buffer chat channel where every message must pass the consensus gate."""

    max_messages: int = 64
    required_voters: frozenset[str] = LOWER_AGENTS
    _messages: deque[AgentMessage] = field(default_factory=deque)
    _proposals: dict[int, ConsensusProposal] = field(default_factory=dict)
    _next_id: int = 1
    _next_proposal_id: int = 1
    _emit_token: object = field(default_factory=object, repr=False)

    def post(
        self,
        sender: str,
        text: str,
        kind: str = "info",
        *,
        approvers: tuple[str, ...] = (),
        now: float | None = None,
        deduplicate: bool = True,
    ) -> ConsensusProposal:
        """Direct posts are not allowed to emit.

        Any call (from HealthAgent or anyone else) is converted into a consensus proposal
        and returns that proposal. Nothing appears on the channel until all required
        voters approve it. The approvers argument is ignored: callers cannot claim
        approval themselves.
        """
        return self.propose(sender, text, kind)

    def _emit(
        self,
        token: object,
        sender: str,
        text: str,
        kind: str,
        approvers: tuple[str, ...],
        proposal_id: int,
        now: float | None,
    ) -> AgentMessage | None:
        """Internal: append an approved message. Only reachable from approve() after consensus."""
        if token is not self._emit_token:
            raise PermissionError("ChatPort messages can only be emitted by the consensus gate")
        if not self.required_voters.issubset(set(approvers)):
            raise PermissionError("ChatPort message lacks consensus from all required voters")
        clean = text.strip()
        if self._messages:
            last = self._messages[-1]
            if last.sender == sender and last.text == clean and last.kind == kind:
                return None  # identical consecutive message already on the channel
        msg = AgentMessage(
            id=self._next_id,
            sender=sender,
            text=clean,
            kind=kind,
            timestamp=now if now is not None else time.time(),
            approvers=approvers,
            proposal_id=proposal_id,
        )
        self._next_id += 1
        self._messages.append(msg)
        while len(self._messages) > self.max_messages:
            self._messages.popleft()
        return msg

    # ---------------------------------------------------------- consensus gate
    def propose(self, sender: str, text: str, kind: str = "info") -> ConsensusProposal:
        """Propose a message for consensus among builder, scout, and defender.

        A proposing required voter (builder/scout/defender) counts as agreeing to its own
        proposal; HealthAgent is not a voter, so its proposals need all three votes. An identical still-pending proposal from the same sender is reused
        instead of creating duplicates.
        """
        clean = text.strip()
        for p in self.pending_proposals():
            if p.proposer == sender and p.text == clean and p.kind == kind:
                return p
        pid = self._next_proposal_id
        self._next_proposal_id += 1
        approvals = {sender} if sender in self.required_voters else set()
        prop = ConsensusProposal(
            proposal_id=pid, proposer=sender, text=clean, kind=kind, approvals=approvals
        )
        self._proposals[pid] = prop
        return prop

    def approve(self, proposal_id: int, voter: str, *, now: float | None = None) -> AgentMessage | None:
        """Sign off on a proposal. Emits exactly one AgentMessage only once all required voters agree."""
        prop = self._proposals.get(proposal_id)
        if prop is None or prop.rejected_by is not None or prop.posted_message_id is not None:
            return None
        if voter not in self.required_voters:
            return None
        prop.approvals.add(voter)
        if self.required_voters.issubset(prop.approvals):
            msg = self._emit(
                self._emit_token,
                prop.proposer,
                prop.text,
                prop.kind,
                tuple(sorted(prop.approvals)),
                prop.proposal_id,
                now,
            )
            prop.posted_message_id = msg.id if msg is not None else -1
            return msg
        return None

    def reject(self, proposal_id: int, voter: str, reason: str = "") -> bool:
        """Reject a proposal so no unilateral message is posted."""
        prop = self._proposals.get(proposal_id)
        if prop is None or prop.posted_message_id is not None:
            return False
        prop.rejected_by = voter
        prop.reject_reason = reason
        return True

    def pending_proposals(self) -> list[ConsensusProposal]:
        return [
            p for p in self._proposals.values()
            if p.rejected_by is None and p.posted_message_id is None
        ]

    # -------------------------------------------------------------- reading
    def read(
        self,
        *,
        since_id: int = 0,
        sender: str | None = None,
        exclude_sender: str | None = None,
        kind: str | None = None,
    ) -> list[AgentMessage]:
        out: list[AgentMessage] = []
        for m in self._messages:
            if m.id <= since_id:
                continue
            if sender is not None and m.sender != sender:
                continue
            if exclude_sender is not None and m.sender == exclude_sender:
                continue
            if kind is not None and m.kind != kind:
                continue
            out.append(m)
        return out

    def recent(self, n: int = 10) -> list[AgentMessage]:
        if n <= 0:
            return []
        return list(self._messages)[-n:]

    def has_retreat_request(self, since_id: int = 0) -> bool:
        return any(m.kind == "retreat" for m in self._messages if m.id > since_id)

    def clear(self) -> None:
        self._messages.clear()
        self._proposals.clear()
