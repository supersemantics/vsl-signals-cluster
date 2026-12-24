"""One set of rules around many Fields, on one machine or through a hub."""
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from vsl_signals_cluster import Cluster, Hub, HubGone, RulesChanged, line
from vsl_signals_cluster.book import read_book
from vsl_signals_cluster.hub import main
from vsl_signals_cluster.line import Connection, HubLedger, HubMemory, Refused
from vsl_signals_field import Agent
from vsl_signals_node import Action, Ask, CannotStart, Node, RuleProblem, Say, check_ledger, hand_over_to

KEY = "k" * 40
ANA, BEN = {"id": "ana"}, {"id": "ben"}
PEOPLE = {"a": "Agent lead", "f": "Field lead", "c": "Cluster lead"}
RULES = '''
business = "T"
[fields.left]
agents = ["l*"]
[fields.right]
agents = ["r*"]
[actions.pay]
args = {amount = "number"}
happened = ["amount"]
[[rule]]
id = "total"
action = "pay"
say = "cluster total"
add_up = "request.amount"
within = "1 day"
never_more_than = 100
otherwise = "ask a person"
[hold]
after_refusals = 3
applies_to = "caller.id"
wrong_result_holds = "cluster"
[people]
approve = ["Cluster lead"]
release = ["Cluster lead"]
'''


class Bank:
    def __init__(self):
        self.paid, self.times = {}, 1

    def pay(self, call):
        self.paid.setdefault(call.id, float(call.args["amount"]) * self.times)

    def look(self, call):
        return {"amount": self.paid[call.id]} if call.id in self.paid else None


def pay(bank, **more):
    return Action("pay", **{"run": bank.pay, "args": {"amount": "number"}, "happened": bank.look, "happened_names": ("amount",),
                            "safe_to_retry": True, **more})


def own(*moves, accept=()):
    return {"business": "T", "rule": [
        {"id": "size", "action": "pay", "say": "own size", "require": "request.amount <= 60"},
        {"id": "right", "action": "pay", "say": "own right", "require": "happened.amount == request.amount"},
        *({"id": m, "action": f"hand_over_to_{m}", "say": "not for ever", "add_up": "times", "never_more_than": 50} for m in moves)],
        "hold": {"after_refusals": 9, "applies_to": "caller.id"}, "handover": {"accept_from": list(accept)},
        "people": {"approve": ["Agent lead"], "release": ["Agent lead"]}}


def shared(*names, rule=(), outside=(), **agents):
    return {"business": "T", "rule": list(rule), "agents": {**{n: {} for n in names}, **agents}, "outside": list(outside),
            "people": {"approve": ["Field lead"], "release": ["Field lead"]}}


def side(cluster, name, bank, agent=None, **more):
    agent = agent or f"{name[0]}1"
    return cluster.add(name, rules=shared(agent, **more), agents=[Agent(agent, own(), [pay(bank)])])[agent]


def ask(node, amount, caller=ANA, **more):
    return node.ask("pay", {"amount": amount}, caller=caller, **more)


@pytest.fixture
def rules(tmp_path):
    (tmp_path / "rules.toml").write_text(RULES)
    return tmp_path / "rules.toml"


@pytest.fixture
def hub(tmp_path, rules):
    with Hub("team", rules=rules, state=tmp_path / "hub", key=KEY, durable=False) as hub:
        yield hub


def machine(hub, **more):
    return Cluster.at(hub.address, key=KEY, who_is=PEOPLE.get, **more)


@pytest.fixture(params=["one folder", "a hub"])
def two(request, tmp_path, rules):
    """The same Cluster twice, as two programs would see it."""
    if request.param == "one folder":
        yield [Cluster("team", rules=rules, state=tmp_path / "s", who_is=PEOPLE.get, durable=False) for _ in range(2)]
    else:
        hub = request.getfixturevalue("hub")
        yield [machine(hub), machine(hub)]


# -- the rules hold everywhere ------------------------------------------

def test_one_total_and_only_the_clusters_people_go_past_it(two):
    bank = Bank()
    left, right = side(two[0], "left", bank), side(two[1], "right", bank)
    assert [ask(left, 60).status, ask(right, 40, BEN).status] == ["done", "done"]
    out = ask(right, 1, BEN)
    assert (out.status, out.reason) == ("waiting", "cluster total")
    for proof in "af":
        with pytest.raises(PermissionError):
            two[1].approve(out.call_id, proof)
    assert two[1].approve(out.call_id, "c").status == "done" and sum(bank.paid.values()) == 101


def test_an_agents_own_rules_still_hold(two):
    assert ask(side(two[0], "left", Bank()), 61).reason == "own size"


def test_nobody_takes_the_last_of_it_twice(two):
    bank = Bank()
    nodes = [side(two[0], "left", bank), side(two[1], "right", bank)]
    start = threading.Barrier(16)

    def go(i):
        start.wait()
        ask(nodes[i % 2], 10, {"id": str(i)})
    threads = [threading.Thread(target=go, args=(i,)) for i in range(16)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sum(bank.paid.values()) == 100


def test_stop_reaches_everyone(two):
    left, right = side(two[0], "left", Bank()), side(two[1], "right", Bank())
    two[0].stop("something is odd", by="a tool")
    assert ask(right, 1).status == ask(left, 1).status == "held"
    for proof in "af":
        with pytest.raises(PermissionError):
            two[1].release("cluster:team", proof, why="x")
    two[1].release("cluster:team", "c", why="fine")
    assert ask(right, 1).status == ask(left, 1).status == "done"


def test_a_wrong_result_anywhere_stops_everyone(two):
    bad = Bank()
    left, right = side(two[0], "left", bad), side(two[1], "right", Bank())
    bad.times = 2
    out = ask(left, 5)
    assert out.status == "drift" and ask(right, 5, BEN).status == "held"
    two[0].settle(out.call_id, "c", happened=True)
    for h in two[0].holds():
        two[0].release(h["key"], "c", why="put right")
    assert ask(right, 5, BEN).status == "done"


def test_refusals_add_up_across_machines(two):
    left, right = side(two[0], "left", Bank()), side(two[1], "right", Bank())
    assert [ask(n, 99).status for n in (left, right, left)] == ["refused"] * 3
    assert ask(right, 1).status == "held" and ask(right, 1, BEN).status == "done"


def test_one_agent_per_case(two):
    left, right = side(two[0], "left", Bank()), side(two[1], "right", Bank())
    assert ask(left, 1, case="c").status == "done" and ask(right, 1, case="c").status == "moved"


# -- cases that cross from one Field to another -------------------------

def steps(*todo):
    def model(messages, tools):
        n = sum("action" in m for m in messages if m["from"] == "model")
        return todo[n] if n < len(todo) else Say("done")
    return model


def crossing(two, bank, left_model, right_model):
    two[0].add("left", rules=shared(l1={"hands_to": ["r1"]}, outside=["r1"]), agents=[
        Agent("l1", own("r1"), [pay(bank), hand_over_to("r1")], left_model, 6)])
    two[1].add("right", rules=shared("r1", outside=["l1"]), agents=[Agent("r1", own(accept=["l1"]), [pay(bank)], right_model, 6)])


def test_a_case_crosses_between_fields_and_machines(two):
    bank = Bank()
    crossing(two, bank, steps(Ask("hand_over_to_r1", {"note": "yours"})), steps(Ask("pay", {"amount": 5})))
    two[0]["left"].run("x", caller=ANA, case="j")
    assert two[1].agents() == [{"agent": "l1", "field": "left", "open_jobs": 1}, {"agent": "r1", "field": "right", "open_jobs": 0}]
    for _ in range(3):
        two[1].carry_on(), two[0].carry_on()
    now = two[0].case("j")
    assert (now["with"], now["status"], now["answer"]) == ("r1", "finished", "done")
    assert [(d["agent"], d["action"]) for d in now["done"]] == [("l1", "hand_over_to_r1"), ("r1", "pay")]
    assert list(bank.paid.values()) == [5.0] and two[0].ledger.verify_integrity() and two[0].ledger.audit().all_passed


def test_what_the_cluster_wants_done_counts_anywhere_in_it(tmp_path, rules):
    rules.write_text(RULES + '[job]\nmust_do = ["pay"]\n')
    for i, (l_model, r_model, end) in enumerate([
            (steps(Ask("pay", {"amount": 1}), Ask("hand_over_to_r1", {"note": "x"})), steps(), "finished"),
            (steps(Ask("hand_over_to_r1", {"note": "x"})), steps(), "out of steps")]):
        both = [Cluster("team", rules=rules, state=tmp_path / str(i), who_is=PEOPLE.get, durable=False)] * 2
        crossing(both, Bank(), l_model, r_model)
        both[0]["left"].run("x", caller=ANA, case="j")
        both[0].carry_on()
        assert (both[0].case("j")["with"], both[0].case("j")["status"]) == ("r1", end)


# -- joining and leaving ------------------------------------------------

def test_a_field_moves_to_another_machine_with_its_open_work(two):
    bank = Bank()
    agent = lambda: [Agent("l1", own(), [pay(bank)], steps(Ask("pay", {"amount": 60}), Ask("pay", {"amount": 50})))]  # noqa: E731
    two[0].add("left", rules=shared("l1"), agents=agent())
    two[0]["left"].run("x", caller=ANA, case="j")
    two[0].remove("left")
    assert two[0].fields == {}
    two[1].add("left", rules=shared("l1"), agents=agent())
    waiting, = two[1].waiting()
    two[1].approve(waiting["call_id"], "c")
    two[1].carry_on()
    assert two[1].case("j")["status"] == "finished" and sum(bank.paid.values()) == 110


def test_more_agents_join_while_it_runs(two):
    ask(side(two[0], "left", Bank()), 60)
    assert ask(side(two[1], "left", Bank(), agent="l2"), 50).status == "waiting"


@pytest.mark.parametrize("field, agent, action, says", [
    ("middle", "l1", {}, "no [fields.middle]"), ("left", "x1", {}, "does not list x1"), ("left", "r1", {}, "does not list r1"),
    ("left", "l1", {"name": "pay2"}, "could be passed under another name"), ("left", "l1", {"risky": False}, "marked as changing nothing"),
    ("left", "l1", {"args": {"amount": "whole number"}}, "must have amount as a number"),
    ("left", "l1", {"happened": None, "happened_names": ()}, "must give happened.amount")])
def test_who_may_not_join(two, field, agent, action, says):
    act = Action(**{"name": "pay", "run": print, "args": {"amount": "number"}, "happened": print, "happened_names": ("amount",), **action})
    with pytest.raises(RuleProblem, match=re.escape(says)):
        two[0].add(field, rules=shared(agent), agents=[Agent(agent, own(), [act])])


def test_a_handover_out_of_the_cluster_must_be_listed(two):
    with pytest.raises(RuleProblem, match="which is not in this Cluster"):
        two[0].add("left", rules=shared(l1={"hands_to": ["bank"]}, outside=["bank"]),
                   agents=[Agent("l1", own("bank"), [pay(Bank()), hand_over_to("bank")])])


def test_nobody_starts_outside_the_cluster_or_in_another_field(tmp_path, rules):
    c = Cluster("team", rules=rules, state=tmp_path / "s", who_is=PEOPLE.get, durable=False)
    side(c, "left", Bank())
    from vsl_signals_field import Field
    with pytest.raises(CannotStart, match="cluster:team"):
        Field("left", rules=shared("l1"), agents=[Agent("l1", own(), [pay(Bank())])], state=tmp_path / "s", who_is=PEOPLE.get)
    with pytest.raises(CannotStart, match="cluster:team"):
        Node("l9", rules=own(), actions=[pay(Bank())], state=tmp_path / "s", who_is=PEOPLE.get)
    rules.write_text(RULES.replace('["l*"]', '["m*"]').replace('["r*"]', '["r*", "l1"]'))
    with pytest.raises(CannotStart, match="field:left"):
        side(Cluster("team", rules=rules, state=tmp_path / "s", who_is=PEOPLE.get, durable=False), "right", Bank(), agent="l1")


@pytest.mark.parametrize("old, new, says", [
    ('agents = ["l*"]', 'agents = "l1"', "List every Field"), ("[actions.pay]", "[actions.play]", "no action called 'pay'"),
    ('args = {amount = "number"}', 'args = {amount = "money"}', "should look like"), ('"cluster"', '"field"', 'must be "cluster"'),
    ('release = ["Cluster lead"]', "", "could never be lifted"), ('business = "T"', "business = ", "could not be read"),
    ('business = "T"', 'business = "T"\noutside = "x"', "outside must be a list"), ("within =", "witin =", "misspelt")])
def test_mistakes_in_the_file(old, new, says):
    assert RULES.count(old) == 1
    with pytest.raises(RuleProblem, match=re.escape(says)):
        read_book("t", RULES.replace(old, new))


# -- the hub ------------------------------------------------------------

def test_the_hubs_ledger_passes_the_nodes_own_test(hub):
    assert check_ledger(lambda: HubLedger(Connection(hub.address, KEY))) == []


def test_a_ledger_of_your_own_at_the_hub(tmp_path, rules):
    from vsl_core import JsonlLedgerStore
    with Hub("team", rules=rules, state=tmp_path / "h", key=KEY, ledger=JsonlLedgerStore(tmp_path / "mine.jsonl"), durable=False) as hub:
        c = machine(hub)
        assert ask(side(c, "left", Bank()), 1).status == "done" and c.ledger.verify_integrity()


def test_strangers(hub, tmp_path, rules):
    with pytest.raises(Refused, match="not this hub's key"):
        Cluster.at(hub.address, key="x" * 40, who_is=str)
    with pytest.raises(ValueError, match="too short"):
        Hub("t", rules=rules, state=tmp_path / "x", key="short")
    with pytest.raises(ValueError, match="encrypted"):
        Hub("t", rules=rules, state=tmp_path / "x", key=KEY, host="0.0.0.0")
    with pytest.raises(ValueError, match="needs its certificate"):
        Connection("hub.example.com:7600", KEY)


@pytest.mark.parametrize("sql", ["ATTACH 'x.db' AS x", "DROP TABLE calls", "PRAGMA synchronous=OFF", "COMMIT", "CREATE TABLE x(y)",
                                 "SELECT load_extension('x')"])
def test_the_key_only_opens_the_rows(hub, sql):
    memory = HubMemory(Connection(hub.address, KEY))
    with pytest.raises(sqlite3.DatabaseError):
        with memory.change() as db:
            db.execute(sql)
    with pytest.raises(sqlite3.DatabaseError):
        memory.rows(sql)
    with pytest.raises(sqlite3.DatabaseError):
        memory.rows("DELETE FROM calls")
    with memory.change() as db:                     # and nobody else is stuck
        db.execute("DELETE FROM calls")


def test_new_rules_reach_every_machine(tmp_path, rules):
    first = Hub("team", rules=rules, state=tmp_path / "h", key=KEY, durable=False)
    c = machine(first, patience=3)
    node = side(c, "left", Bank())
    assert ask(node, 1).status == "done"
    port = int(first.address.rpartition(":")[2])
    first.close()
    rules.write_text(RULES.replace("never_more_than = 100", "never_more_than = 2"))
    with Hub("team", rules=rules, state=tmp_path / "h", key=KEY, port=port, durable=False) as again:
        with pytest.raises(RulesChanged):
            ask(node, 50)
        assert ask(side(machine(again), "left", Bank()), 50).status == "waiting"


def test_nothing_happens_without_the_hub(tmp_path, rules):
    first = Hub("team", rules=rules, state=tmp_path / "h", key=KEY, durable=False)
    bank = Bank()
    node = side(machine(first, patience=0.3), "left", bank)
    port = int(first.address.rpartition(":")[2])
    first.close()
    with pytest.raises(HubGone):
        ask(node, 5)
    assert bank.paid == {}
    with Hub("team", rules=rules, state=tmp_path / "h", key=KEY, port=port, durable=False):
        assert ask(node, 5).status == "done"


def test_a_machine_that_dies_part_way_blocks_nobody(hub, monkeypatch):
    memory = HubMemory(Connection(hub.address, KEY))
    held = memory._begin()
    held.ask({"do": "sql", "sql": "INSERT INTO about VALUES('half', 'x')", "args": []})
    held.close()
    with memory.change() as db:
        assert db.execute("SELECT * FROM about WHERE name='half'").fetchone() is None
    from vsl_signals_cluster import hub as module
    monkeypatch.setattr(module, "QUIET", 0.3)
    silent = memory._begin()                        # connected, but says nothing more
    start = time.monotonic()
    with memory.change():
        pass
    assert time.monotonic() - start < 5
    silent.close()


def test_a_late_save_cannot_follow_a_no(hub):
    memory = HubMemory(Connection(hub.address, KEY))
    assert memory.hub.ask({"do": "saved", "id": "n1"})["saved"] is False
    late = memory._begin()
    late.ask({"do": "sql", "sql": "INSERT INTO about VALUES('late', 'x')", "args": []})
    with pytest.raises((OSError, ValueError)):
        late.ask({"do": "save", "id": "n1"})
    assert memory.rows("SELECT * FROM about WHERE name='late'") == []


def test_every_machine_uses_the_hubs_clock(hub, monkeypatch):
    ask(side(machine(hub), "left", Bank()), 60)
    real = time.time

    class Wrong:
        monotonic, sleep = staticmethod(time.monotonic), staticmethod(time.sleep)
        time = staticmethod(lambda: real() + 3 * 86400)
    monkeypatch.setattr(line, "time", Wrong)
    assert ask(side(machine(hub), "right", Bank()), 60).status == "waiting"


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("part", range(3))
def test_the_line_breaks_at_every_message(hub, monkeypatch, when, part):
    """Whatever is lost, and wherever: paid once at most, and once in the end."""
    count, stop_at, real = 0, None, line.receive

    def receive(file):
        nonlocal count, stop_at
        count += 1
        if count == stop_at:
            stop_at = None
            if when == "after":
                real(file)                          # the hub did it, but we never hear
            raise ConnectionError("cut")
        return real(file)
    monkeypatch.setattr(line, "receive", receive)
    bank = Bank()
    c = machine(hub)
    node = side(c, "left", bank)

    def tell(call, at):
        nonlocal count, stop_at
        count, stop_at = 0, at
        try:
            ask(node, 0.01, call_id=call)
        except HubGone:
            c.resume()
            if not node._memory.rows("SELECT 1 FROM calls WHERE id=?", call):
                ask(node, 0.01, call_id=call)
        stop_at = None
        assert ask(node, 0.01, call_id=call).status == "done", at
        assert list(bank.paid).count(call) == 1 and len(node._memory.rows("SELECT 1 FROM calls WHERE id=?", call)) == 1
        return count
    messages = tell("whole", None)
    assert messages > 20
    for at in range(1 + part, messages + 1, 3):
        tell(f"cut-{at}", at)
    assert c.ledger.verify_integrity() and c.ledger.audit().all_passed and c.holds() == []


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl to make a certificate")
def test_an_encrypted_line(tmp_path, rules):
    pem, key = tmp_path / "hub.pem", tmp_path / "hub.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(pem), "-days", "2",
                    "-subj", "//CN=localhost" if sys.platform == "win32" else "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                   check=True, capture_output=True)
    with Hub("team", rules=rules, state=tmp_path / "h", key=KEY, cert=str(pem), cert_key=str(key), durable=False) as hub:
        address = "localhost:" + hub.address.rpartition(":")[2]
        assert ask(side(Cluster.at(address, key=KEY, ca=str(pem), who_is=PEOPLE.get), "left", Bank()), 1).status == "done"
        with pytest.raises(OSError):                # an unencrypted visitor gets nowhere
            Connection(address, KEY, patience=0.2)


def test_the_command(tmp_path, rules, capsys, monkeypatch):
    assert main(["key"]) == 0 and len(capsys.readouterr().out.strip()) >= 40
    monkeypatch.setenv("SIGNALS_HUB_KEY", "")
    assert main(["run", str(rules), "--name", "t", "--state", str(tmp_path / "h")]) == 1
    assert "too short" in capsys.readouterr().out


def test_the_swarm():
    file = Path(__file__).parents[1] / "examples" / "swarm" / "swarm.py"
    done = subprocess.run([sys.executable, str(file)], capture_output=True, text=True, timeout=110)
    assert "alone: $3,000 paid, 0 waiting" in done.stdout and "Cluster:        $990 paid, 67 waiting" in done.stdout, done.stderr[-2000:]


def test_the_hub_is_killed_in_the_middle_of_busy_work(tmp_path, rules):
    """A real hub program, killed without warning and started again, while two machines keep asking."""
    import os
    import socket
    rules.write_text(RULES.replace("never_more_than = 100", "never_more_than = 1000"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def start():
        p = subprocess.Popen([sys.executable, "-m", "vsl_signals_cluster.hub", "run", str(rules), "--name", "team", "--state",
                              str(tmp_path / "h"), "--port", str(port)], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "SIGNALS_HUB_KEY": KEY})
        assert "is at" in p.stdout.readline()
        return p
    running, bank = start(), Bank()
    try:
        both = [Cluster.at(f"127.0.0.1:{port}", key=KEY, who_is=PEOPLE.get) for _ in range(2)]
        nodes = [side(both[0], "left", bank), side(both[1], "right", bank)]

        def go(i):
            for j in range(12):
                call = f"{i}-{j}"
                try:
                    ask(nodes[i % 2], 1, {"id": str(i)}, call_id=call)
                except HubGone:
                    pass
        threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
        [t.start() for t in threads]
        for _ in range(3):
            time.sleep(0.7)
            running.kill()
            running.wait()
            running = start()
        [t.join() for t in threads]
        [c.resume() for c in both]
        for i in range(4):
            for j in range(12):
                assert ask(nodes[i % 2], 1, {"id": str(i)}, call_id=f"{i}-{j}").status == "done"
        assert len(bank.paid) == 48 and both[0].holds() == []
        assert both[0].ledger.verify_integrity() and both[0].ledger.audit().all_passed
    finally:
        running.kill()
        running.wait()


@pytest.mark.parametrize("reached", [True, False])
def test_the_reply_to_a_save_is_lost(hub, monkeypatch, reached):
    """The one moment a machine can't know by itself whether its change was saved."""
    memory, real = HubMemory(Connection(hub.address, KEY)), line._Line.ask
    cut = [True]

    def ask_(self, message):
        if message.get("do") == "save" and cut:
            cut.clear()
            if reached:
                real(self, message)
            raise ConnectionError("cut")
        return real(self, message)
    monkeypatch.setattr(line._Line, "ask", ask_)

    def change():
        with memory.change() as db:
            db.execute("INSERT INTO about VALUES('mine', 'x')")
    if reached:
        change()
    else:
        with pytest.raises(HubGone):
            change()
    assert len(memory.rows("SELECT * FROM about WHERE name='mine'")) == reached


def test_dead_lines_are_not_tried_one_by_one(tmp_path, rules):
    first = Hub("team", rules=rules, state=tmp_path / "h", key=KEY, durable=False)
    to = Connection(first.address, KEY)
    open_ = [line._Line(to) for _ in range(30)]
    [to._keep(x) for x in open_]
    port = int(first.address.rpartition(":")[2])
    first.close()
    with Hub("team", rules=rules, state=tmp_path / "h", key=KEY, port=port, durable=False):
        start = time.monotonic()
        to.ask({"do": "last"})
        assert time.monotonic() - start < 4


def test_the_vocabulary_is_the_same_in_all_three_repos():
    """Edit the Node's copy and copy it to the other two. Needs the three folders side by side."""
    here = Path(__file__).parents[1]
    copies = [here.parent / f"vsl-signals-{r}" / "VOCABULARY.md" for r in ("node", "field", "cluster")]
    if not all(c.exists() for c in copies):
        pytest.skip("the other repos are not beside this one")
    assert len({c.read_text(encoding="utf-8") for c in copies}) == 1
