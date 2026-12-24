"""The Cluster's rules file.

It is read at the hub, where there are no agents, so it says itself which
actions its rules are about and who may join.
"""
from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from fnmatch import fnmatchcase
from typing import Any

from vsl_signals_field import Agent
from vsl_signals_node import Action, Rulebook, RuleProblem, load_rules
from vsl_signals_node.rules import KINDS


@dataclass(frozen=True)
class Book:
    rules: Rulebook
    fields: Mapping[str, tuple[str, ...]]           # which agents each Field may bring. "worker-*" is allowed
    actions: Mapping[str, Action]                   # what each action must look like, wherever it runs
    outside: tuple[str, ...]
    fingerprint: str

    def field_of(self, agent: str) -> list[str]:
        return [f for f, names in self.fields.items() if any(fnmatchcase(agent, n) for n in names)]

    def why_not(self, field: str, agents: Iterable[Agent]) -> list[str]:
        """What keeps this Field from joining."""
        if field not in self.fields:
            return [f"The Cluster's file has no [fields.{field}]"]
        out = []
        for a in agents:
            if self.field_of(a.name) != [field]:
                out.append(f"The Cluster's file does not list {a.name} under [fields.{field}] only")
            for x in a.actions:
                if x.hands_over_to:
                    if not self.field_of(x.hands_over_to) and x.hands_over_to not in self.outside:
                        out.append(f"{a.name} hands cases to {x.hands_over_to}, which is not in this Cluster. "
                                   "If that is right, list it under outside")
                    continue
                here = self.actions.get(x.name)
                if here is None:
                    if x.risky:
                        out.append(f"{a.name}: {x.name} is risky, and the Cluster's file has no [actions.{x.name}]. "
                                   "Its limits could be passed under another name")
                    continue
                if not x.risky:
                    out.append(f"{a.name}: {x.name} is marked as changing nothing, but the Cluster has rules for it")
                out += [f"{a.name}: {x.name} must have {k} as a {kind}" for k, kind in here.args.items() if x.args.get(k) != kind]
                out += [f"{a.name}: {x.name} must give fact.{k}" for k in here.fact_names if k not in x.fact_names]
                out += [f"{a.name}: {x.name} must give happened.{k}" for k in here.happened_names if k not in x.happened_names]
        return out


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def read_book(name: str, text: str) -> Book:
    """Raises RuleProblem listing every fault."""
    try:
        data = tomllib.loads(text, parse_float=Decimal)
    except tomllib.TOMLDecodeError as error:
        raise RuleProblem([f"The Cluster's file could not be read: {error}"]) from error
    stop: list[str] = []
    fields, actions, outside = data.pop("fields", None), data.pop("actions", {}), data.pop("outside", [])
    if not _names(outside):
        stop.append('outside must be a list of names, like ["courier"]')
        outside = []
    if not isinstance(fields, Mapping) or not fields or not all(
            isinstance(v, Mapping) and set(v) == {"agents"} and _names(v["agents"]) for v in fields.values()):
        stop.append('List every Field in the Cluster\'s file, like [fields.refunds] with agents = ["desk", "worker-*"]')
        fields = {}
    known = {}
    for a, shape in (actions.items() if isinstance(actions, Mapping) else [("", None)]):
        if not isinstance(shape, Mapping) or set(shape) - {"args", "facts", "happened"} or not isinstance(shape.get("args", {}), Mapping) \
                or not _names(shape.get("facts", [])) or not _names(shape.get("happened", [])) \
                or any(k not in KINDS for k in shape.get("args", {}).values()):
            stop.append(f"[actions.{a}] should look like: args = {{amount = \"number\"}}, facts = [\"customer\"], happened = [\"amount\"]")
            continue
        known[a] = Action(a, run=lambda call: None, args=dict(shape.get("args", {})), fact_names=tuple(shape.get("facts", [])),
                          happened_names=tuple(shape.get("happened", [])))
    rules = None
    try:
        rules = load_rules(data, known.values(), level=f"cluster:{name}",
                           members=tuple(n for f in fields.values() for n in f["agents"]))
    except RuleProblem as error:
        stop += error.problems
    if stop:
        raise RuleProblem(dict.fromkeys(stop))
    return Book(rules, {f: tuple(v["agents"]) for f, v in fields.items()}, known, tuple(outside),
                hashlib.sha256(f"{name}\n{text}".encode()).hexdigest())
