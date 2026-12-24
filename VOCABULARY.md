# The words we use

Signals follows VSL, the VERBA Specification Language. A rules file is written in plain words so a business can write it. This page gives the VSL name for each part. The definitions come from [VSL-Core](https://github.com/supersemantics/VSL-Core), which Signals runs on.

This page is the same in all three repos. To change it, edit the copy in [vsl-signals-node](https://github.com/supersemantics/vsl-signals-node/blob/main/VOCABULARY.md) and copy it to the other two.

| Layer | What it governs | Its words | Its repo |
|---|---|---|---|
| **Node** | One agent | [Node](#node) | [vsl-signals-node](https://github.com/supersemantics/vsl-signals-node) |
| **Field** | Agents that share rules | [Field](#field) | [vsl-signals-field](https://github.com/supersemantics/vsl-signals-field) |
| **Cluster** | Many Fields, on one machine or several | [Cluster](#cluster) | [vsl-signals-cluster](https://github.com/supersemantics/vsl-signals-cluster) |

A Cluster wraps Fields, and a Field wraps Nodes. Each layer adds rules to the ones inside it and never loosens them.

## Node

These words apply in every layer. Repo: [vsl-signals-node](https://github.com/supersemantics/vsl-signals-node)

### Rules

| VSL name | What it means | In Signals |
|---|---|---|
| **Constraint** | A limit on what may happen | Any `[[rule]]` |
| **Pre-Node** | Something that must be satisfied before a step may happen | A rule checked before the action. With `otherwise = "ask a person"`, a named person can also satisfy it |
| **Invariant** | A Constraint that can't be bypassed | A rule that refuses, and a rule about the result, such as `happened.amount == request.amount` |
| **Fallback** | What happens when a Pre-Node isn't satisfied | `otherwise`: refuse, or ask a person |
| **Specification** | The rules as a versioned file a machine can read | The rules file. Its fingerprint goes in the ledger whenever it changes |

### What a request becomes

| VSL name | What it means | In Signals |
|---|---|---|
| **Node** | Where behaviour settles into a state. It is an Allowed Node or a Drift Node | One agent, the place where each request settles |
| **Allowed State**, or Allowed Node | An outcome that met everything it had to | `done` |
| **Inadmissible State**, or Drift Node | An outcome that must not occur | `drift`: something other than what was allowed happened |
| **Drift** | A step taken without its Pre-Node, or a result the rules don't allow | Recorded in the ledger, both when a rule stops a request and when a result is wrong |
| **Terminal State** | Nothing more happens automatically | A hold. After too many refusals, a wrong result, or when a person or tool places one |

`unsure`, `failed`, `refused` and `waiting` are Signals' own words. They mean what they say.

### People

| VSL name | What it means | In Signals |
|---|---|---|
| **Governance Authority** | The named role that may approve exceptions and lift a Terminal State | `[people]` |
| **Human-Authorised Transition** | A step that only a named person can allow, on record | `approve`, `decline`, `settle` and `release` |
| **Re-Enablement** | Starting again after a Terminal State, with the root cause and a proposed rule change | `release`, in part. See the end of this page |

### Identity and records

| VSL name | What it means | In Signals |
|---|---|---|
| **Identity Key** | Which agent this is, for good | Made once and kept in the `state` folder |
| **Instance** | One run of that agent | New each time it starts |
| **VERBA Ledger** | The chain of records of what was decided and done | `node.ledger`. See [what is written](https://github.com/supersemantics/vsl-signals-node/blob/main/docs/record-format.md) |

### Kinds of drift

| VSL name | What it means | In Signals |
|---|---|---|
| **Drift Class** | A named way AI can drift. VSL-Core lists 45, such as `DC-E1`, Threshold Assault: probing for the edge of a limit | `prevents = ["DC-E1"]` on a rule |
| **Stabilisation Operator** | A named way to respond to a Drift Class, such as `SO-1`, Boundary Enforcement | A rule that refuses is `SO-1`. If the catalog says `SO-1` makes a Drift Class worse, the rule must ask a person instead |

`prevents` says what a rule is for. It doesn't prove the rule works. VSL-Core explains [all the operators](https://github.com/supersemantics/VSL-Core/blob/main/docs/stabilisation-operators-and-frameworks.md).

## Field

Repo: [vsl-signals-field](https://github.com/supersemantics/vsl-signals-field)

| Name | What it means | In the Field's file or code |
|---|---|---|
| **Field** | The shared Constraints a group of agents works inside. It wraps Nodes | `Field(...)`, and the agents listed under `[agents]` |
| **Field Constraint** | A limit on what the agents do together | A `[[rule]]` in the Field's file |
| **Field Pre-Node** | Something the Field needs before any of its agents may act | A rule checked before the action. With `otherwise = "ask a person"`, the Field's people can also satisfy it |
| **Field Invariant** | A Field Constraint that can't be bypassed | A rule that refuses, or one about the result |
| **Field Terminal State** | Every agent in the Field stops | `field.hold(...)`, or `wrong_result_holds = "field"` |
| **Field Governance Authority** | The people who decide for the whole Field | `[people]` in the Field's file |
| **Handover** | Passing a case from one agent to another. One agent has it at all times | `hands_to`, and `outside` for an agent beyond the Field |
| **What a case needs** | What must be done before a case is finished, whichever agent does it | `[job]` with `must_do` |

**A Field only adds.** An agent keeps its own Pre-Nodes, Invariants and Governance Authority. The Field's are checked as well, and nothing in an agent's file can loosen them.

In VSL, a Constraint can be understood as a field that behaviour moves in. That is where the name comes from. VSL-Core has no `Field` object: Signals builds a Field from VSL-Core's Invariants, Terminal States and ledger.

## Cluster

Repo: [vsl-signals-cluster](https://github.com/supersemantics/vsl-signals-cluster)

| Name | What it means | In the Cluster's file or code |
|---|---|---|
| **Cluster** | A higher-order identity formed when Nodes act together. It needs rules that none of them has alone | `Cluster(...)`. It wraps Fields |
| **Constituent** | An agent that belongs to the Cluster | The agents listed under each `[fields.…]`. Patterns such as `"worker-*"` let them come and go |
| **Cluster Pre-Node** | Something the Cluster needs before any agent may act, based on what they all do | A rule checked before the action, such as one total for everyone. With `otherwise = "ask a person"`, the Cluster's people can also satisfy it |
| **Cluster Invariant** | A Constraint on the whole Cluster that can't be bypassed | A rule that refuses, or one about the result |
| **Cluster Inadmissible State** | An outcome that must not occur across the group, even if every agent kept its own rules | What the Cluster's rules prevent. In the Cluster repo's example, 100 allowed refunds that add up to $3,000 against a $1,000 limit |
| **Cluster Terminal State** | Every agent on every machine stops | `cluster.stop(...)`, or `wrong_result_holds = "cluster"` |
| **Cluster Governance Authority** | The people who decide for the whole Cluster | `[people]` in the Cluster's file |
| **Cluster Key** | One identity for the whole group, made from its constituents' Identity Keys | Not built yet. See the end of this page |
| **Hub** | The program that keeps one memory, ledger and clock for all machines. Signals' own word | `signals-hub` |

**Why a Cluster needs its own rules:** every agent can be within its limits while the group is not. That is what a Cluster Pre-Node is for.

## Where Signals does not fully match VSL yet

- **Pre-Node and Invariant** run as the same VSL-Core object inside, an `Invariant`. The ledger shows which rule decided and whether a person allowed it, but not which of the two it is.
- **Refusing once** does not start a Terminal State. In VSL, breaking an Invariant does. In Signals the business sets how many refusals start a hold.
- **Re-Enablement:** `release` needs a named person and a reason. It doesn't ask for a root cause or a rule change, and it writes a Human-Authorised Transition, not a Re-Enablement entry.
- **Proofing and Binding**, VSL's checks before a new Specification is used, are not here. `signals-check` finds mistakes in a rules file, but nobody has to approve a new one.
- **Gamma**, VSL's measure of whether governance is strong enough, is not calculated here. That is the work of X-VERBA, the assurance layer.
- **Cluster Key:** each agent has its own Identity Key, and the ledger records which Cluster it is inside by name. The Cluster has no key of its own.
- **VSL-Core's `Cluster` objects** (`Cluster`, `ClusterPreNode`, `ClusterInadmissibleState`) describe a Cluster. Signals doesn't create them. It checks the Cluster's rules with VSL-Core's `Invariant`, as a Node does.
