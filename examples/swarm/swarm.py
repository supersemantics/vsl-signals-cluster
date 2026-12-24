"""100 agents in 4 separate programs, each giving one $30 refund at the same moment.

    python examples/swarm/swarm.py

First every program works alone. Then the same programs join a Cluster through
a hub. The programs share nothing but the hub's address and key, just as they
would on four machines. No AI account is needed: nothing here uses a model.
"""
import os
import secrets
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from vsl_signals_cluster import Cluster, Hub
from vsl_signals_field import Agent, Field
from vsl_signals_node import Action

HERE = Path(__file__).parent
PROGRAMS, EACH, AMOUNT = 4, 25, 30


def who_is(proof):
    return {"finance-token": "Head of finance"}.get(proof)


def workers(region, first):
    """Each has its own pretend bank account to pay from."""
    paid = {}

    def refund(call):
        paid[call.id] = int(call.args["amount"])

    action = Action("refund", args={"amount": "whole number"}, run=refund, safe_to_retry=True,
                    happened=lambda call: {"amount": paid[call.id]} if call.id in paid else None, happened_names=("amount",))
    return paid, [Agent(f"{region}-{first + i}", HERE / "worker_rules.toml", [action]) for i in range(EACH)]


def program(number, folder, address):
    """What runs in each of the four programs."""
    region = "north" if number % 2 == 0 else "south"
    paid, agents = workers(region, number * EACH)
    if address == "alone":
        rules = {**tomllib.loads((HERE / "field_rules.toml").read_text("utf-8")), "agents": {a.name: {} for a in agents}}
        field = Field(f"refunds-{region}", rules=rules, agents=agents, state=Path(folder) / str(number), who_is=who_is)
    else:
        cluster = Cluster.at(address, key=os.environ["SIGNALS_HUB_KEY"], who_is=who_is)
        rules = {**tomllib.loads((HERE / "field_rules.toml").read_text("utf-8")), "agents": {a.name: {} for a in agents}}
        field = cluster.add(f"refunds-{region}", rules=rules, agents=agents)
    print("ready", flush=True)
    sys.stdin.readline()                            # so that all four start together
    with ThreadPoolExecutor(EACH) as pool:
        out = list(pool.map(lambda a: field[a.name].ask("refund", {"amount": AMOUNT}, caller={"id": a.name}).status, agents))
    print(sum(paid.values()), out.count("waiting"), flush=True)


def swarm(folder, address, key=""):
    """Start the four programs together. Returns what was paid, how many wait for a person, and the time."""
    env = {**os.environ, "SIGNALS_HUB_KEY": key}
    running = [subprocess.Popen([sys.executable, __file__, str(n), str(folder), address], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, env=env) for n in range(PROGRAMS)]
    try:
        for p in running:
            assert p.stdout.readline().strip() == "ready", "A program could not start"
        start = time.time()
        for p in running:
            p.stdin.write("go\n")
            p.stdin.flush()
        results = [p.stdout.readline().split() for p in running]
        took = time.time() - start
        return sum(int(r[0]) for r in results), sum(int(r[1]) for r in results), took
    finally:
        for p in running:
            p.communicate(timeout=30)


def main():
    if len(sys.argv) > 1:
        return program(int(sys.argv[1]), sys.argv[2], sys.argv[3])
    print(f"{PROGRAMS * EACH} agents in {PROGRAMS} programs each refund ${AMOUNT}. The shop's limit is $1,000 a day.\n")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        paid, waiting, took = swarm(folder, "alone")
        print(f"Every program alone: ${paid:,} paid, {waiting} waiting for a person")
        key = secrets.token_urlsafe(32)
        with Hub("shop", rules=HERE / "cluster_rules.toml", state=Path(folder) / "hub", key=key) as hub:
            paid, waiting, took = swarm(folder, hub.address, key)
        print(f"As a Cluster:        ${paid:,} paid, {waiting} waiting for a person ({took:.0f} seconds)")


if __name__ == "__main__":
    sys.exit(main())
