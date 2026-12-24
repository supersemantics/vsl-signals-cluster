"""A Cluster wraps Fields. It adds to their rules and never loosens them.

On one machine, give it a folder:

    cluster = Cluster("shop", rules="cluster_rules.toml", state="state", who_is=who_is)

On several, run `signals-hub` on one of them. The rules come from the hub, so
no machine can bring its own:

    cluster = Cluster.at("hub.example.com:7600", key=key, ca="hub.pem", who_is=who_is)

Then, on each machine:

    refunds = cluster.add("refunds", rules="refunds_rules.toml", agents=[Agent(...), Agent(...)])
"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from vsl_signals_field import Agent, Field
from vsl_signals_node import FileLedger, FolderPost, Node, Outcome, Run, RuleProblem
from vsl_signals_node.memory import Memory, unpack

from .book import read_book
from .line import Connection, HubLedger, HubMemory, HubPost


class Cluster:
    """who_is turns proof of identity into a person's name, as in a Node.

    The people in the Cluster's file may decide anything in it. The people in
    a Field's file may decide what that Field's rules ask, and so on inwards.
    """

    def __init__(self, name: str, *, rules: str | Path, state: str | Path, who_is: Callable[[Any], str | None],
                 ledger: Any = None, clock: Callable[[], float] = time.time, durable: bool = True):
        book = read_book(name, Path(rules).read_text(encoding="utf-8"))
        folder = Path(state)
        folder.mkdir(parents=True, exist_ok=True)
        self._set_up(name, book, Memory(folder, durable),
                     FileLedger(folder / "evidence.jsonl", fsync=durable) if ledger is None else ledger,
                     FolderPost(folder / "post"), who_is, clock)

    @classmethod
    def at(cls, address: str, *, key: str, who_is: Callable[[Any], str | None], ca: str | None = None,
           patience: float = 20) -> Cluster:
        """Join a Cluster through its hub. `ca` is the hub's certificate, needed from another machine."""
        hub = Connection(address, key, ca, patience)
        self = cls.__new__(cls)
        self._set_up(hub.name, read_book(hub.name, hub.rules), HubMemory(hub), HubLedger(hub), HubPost(hub), who_is, hub.clock)
        return self

    def _set_up(self, name, book, memory, ledger, post, who_is, clock) -> None:
        self.name, self.book, self.rules = name, book, book.rules
        self._memory, self._ledger, self._post, self._who_is, self._clock = memory, ledger, post, who_is, clock
        self.fields: dict[str, Field] = {}          # the ones running here

    def add(self, field: str, *, rules: str | Path | Mapping[str, Any], agents: Iterable[Agent]) -> Field:
        """Start a Field, or part of one, here. It can join at any time, and carries on with its open cases."""
        agents = [Agent(a.name, a.rules, tuple(a.actions), a.model, a.most_steps) for a in agents]
        problems = self.book.why_not(field, agents)
        if field in self.fields:
            problems.append(f"{field} is already running here")
        if problems:
            raise RuleProblem(dict.fromkeys(problems))
        self.fields[field] = Field(field, rules=rules, agents=agents, state=self._memory, ledger=self._ledger, post=self._post,
                                   who_is=self._who_is, clock=self._clock, inside=[self.rules])
        return self.fields[field]

    def remove(self, field: str) -> None:
        """Stop running a Field here. Its cases stay in the memory, so it can be started again on any machine."""
        del self.fields[field]

    def __getitem__(self, field: str) -> Field:
        return self.fields[field]

    def _node(self) -> Node:
        if not self.fields:
            raise ValueError("Add a Field first")
        return next(iter(next(iter(self.fields.values())).agents.values()))

    @property
    def ledger(self):
        """The one VSL-Core ledger for the whole Cluster."""
        return self._node().ledger

    # -- work here ------------------------------------------------------

    def carry_on(self) -> list[Run]:
        """Let every agent here do what it can, until nothing moves. Call it now and then on every machine."""
        moved, quiet = [], 0
        while quiet < 2:
            now = [r for f in self.fields.values() for r in f.carry_on()]
            moved += now
            quiet = 0 if now else quiet + 1
        return moved

    def resume(self) -> list[Outcome]:
        """After a crash, or after the hub was lost: finish what was under way here."""
        return [o for f in self.fields.values() for o in f.resume()]

    # -- the whole Cluster, on every machine ----------------------------

    def agents(self) -> list[dict[str, Any]]:
        """Every agent that ever joined: its Field, and how many of its jobs are still open."""
        open_ = {r["agent"]: r["n"] for r in self._memory.rows(
            "SELECT agent, COUNT(*) AS n FROM runs WHERE status IN ('running','waiting','held') GROUP BY agent")}
        inside = {r["name"][7:]: unpack(r["value"]) for r in self._memory.rows("SELECT name, value FROM about WHERE name LIKE 'inside:%'")}
        return [{"agent": a, "field": levels[0].split(":", 1)[1], "open_jobs": open_.get(a, 0)} for a, levels in sorted(inside.items())]

    def case(self, case: str) -> dict[str, Any]:
        """Who has a case now, how it stands, and everything done in it, by any agent on any machine."""
        runs = self._memory.rows("SELECT agent, status, messages FROM runs WHERE in_case=? ORDER BY rowid", case)
        if not runs:
            raise ValueError("There is no such case")
        now = [r for r in runs if r["status"] != "handed over"]
        said = [m["text"] for m in unpack(now[-1]["messages"]) if m["from"] == "model" and "text" in m] if now else []
        return {"with": now[-1]["agent"] if now else None, "status": now[-1]["status"] if now else "handed over",
                "answer": said[-1] if said else None,
                "done": [dict(r) for r in self._memory.rows(
                    "SELECT agent, id AS call_id, action, status, reason FROM calls WHERE in_case=? "
                    "AND status NOT IN ('invalid','moved') ORDER BY rowid", case)]}

    def waiting(self) -> list[dict[str, Any]]:
        """Everything that needs a person, from the agents running here."""
        return [{"field": name, **w} for name, f in self.fields.items() for w in f.waiting()]

    def approve(self, call_id: str, proof: Any) -> Outcome:
        return self._with(call_id).approve(call_id, proof)

    def decline(self, call_id: str, proof: Any) -> Outcome:
        return self._with(call_id).decline(call_id, proof)

    def settle(self, call_id: str, proof: Any, *, happened: bool) -> Outcome:
        return self._with(call_id).settle(call_id, proof, happened=happened)

    def _with(self, call_id: str) -> Field:
        found = [w["field"] for w in self.waiting() if w["call_id"] == call_id]
        if not found:
            raise ValueError("No agent running here has that request waiting for a person")
        return self.fields[found[0]]

    def holds(self) -> list[dict[str, Any]]:
        return self._node().holds()

    def stop(self, why: str, *, by: str) -> None:
        """Stop every agent on every machine, until one of the Cluster's people releases it."""
        self._node().hold(why, by=by, key=self.rules.level)

    def release(self, key: str, proof: Any, *, why: str) -> None:
        placed_by = next((h["agent"] for h in self.holds() if h["key"] == key), None)
        here = {n: node for f in self.fields.values() for n, node in f.agents.items()}
        here.get(placed_by, self._node()).release(key, proof, why=why)
