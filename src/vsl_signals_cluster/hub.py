"""The hub: one small program that keeps the Cluster's memory, ledger and post.

    signals-hub key                                             make a key
    signals-hub run cluster_rules.toml --name shop --state state

The key is read from SIGNALS_HUB_KEY. To let other machines in, add
`--host 0.0.0.0 --cert hub.pem --cert-key hub.key`.

Whoever has the key can change the memory, so treat it like the `state` folder
itself: give it to your own machines only, and never to a model.
"""
from __future__ import annotations

import argparse
import hmac
import os
import secrets
import socket
import socketserver
import sqlite3
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any

from vsl_core.ledger import LedgerEntry
from vsl_signals_node import FileLedger, FolderPost, RuleProblem
from vsl_signals_node.ledger import Together
from vsl_signals_node.memory import Memory, pack, unpack

from .book import read_book
from .line import LOCAL, receive, send

TURN = 60                                           # seconds anyone waits for their turn to change something
QUIET = 30                                          # seconds a change may go quiet before it is undone
PAGE = 500
READS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
WRITES = READS | {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


def _only(allowed: set[int]):
    """Agents may read and change rows. Nothing else a database can do."""
    return lambda what, *_: sqlite3.SQLITE_OK if what in allowed else sqlite3.SQLITE_DENY


class Hub:
    """Runs in the background until close(). `with Hub(...) as hub:` works too."""

    def __init__(self, name: str, *, rules: str | Path, state: str | Path, key: str, host: str = "127.0.0.1", port: int = 0,
                 cert: str | None = None, cert_key: str | None = None, ledger: Any = None, durable: bool = True):
        if len(key) < 32:
            raise ValueError("The key is too short to be safe. Make one with: signals-hub key")
        if host not in LOCAL and not cert:
            raise ValueError("Other machines may only connect over an encrypted line. Give the hub a certificate with cert=")
        self.name, self.rules = name, Path(rules).read_text(encoding="utf-8")
        self.fingerprint = read_book(name, self.rules).fingerprint
        self._key = key
        folder = Path(state)
        folder.mkdir(parents=True, exist_ok=True)
        self.memory = Memory(folder, durable)
        self.ledger = FileLedger(folder / "evidence.jsonl", fsync=durable) if ledger is None else ledger
        self.post = FolderPost(folder / "post")
        self._turn = threading.Lock()
        with self.memory.change() as db:
            db.execute("CREATE TABLE IF NOT EXISTS saves(id TEXT PRIMARY KEY, saved INTEGER, at REAL)")
            db.execute("DELETE FROM saves WHERE at<?", (time.time() - 86400,))
        self._open: set[Any] = set()
        self._tls = None
        if cert:
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._tls.minimum_version = ssl.TLSVersion.TLSv1_3
            self._tls.load_cert_chain(cert, cert_key)
        hub = self

        class Visitor(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                hub._visit(self.request)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = sys.platform != "win32"   # on Windows it would let two hubs share a port
            daemon_threads = True
            request_queue_size = 256

            def handle_error(self, request, client_address) -> None:
                pass                                # a visitor's line broke. Its change was undone

        self._server = Server((host, port), Visitor)
        self.address = f"{host}:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def __enter__(self) -> Hub:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        for line in list(self._open):
            try:
                line.shutdown(socket.SHUT_RDWR)     # its own thread then closes it, and undoes any open change
            except OSError:
                pass

    # -- one visitor ----------------------------------------------------

    def _visit(self, plain) -> None:
        plain.settimeout(10)                        # strangers get ten seconds to show the key
        line = self._tls.wrap_socket(plain, server_side=True) if self._tls else plain
        self._open.add(line)
        file = line.makefile("rwb")
        try:
            hello = receive(file)
            if not isinstance(hello.get("key"), str) or not hmac.compare_digest(hello["key"].encode(), self._key.encode()):
                send(file, {"problem": "key", "why": "That is not this hub's key"})
                return
            if hello.get("rules") not in (None, self.fingerprint):
                send(file, {"problem": "rules", "why": "The rules have changed"})
                return
            send(file, {"name": self.name, "rules": self.rules, "fingerprint": self.fingerprint, "now": time.time()})
            line.settimeout(None)
            while True:
                message = receive(file)
                if message.get("do") == "begin":
                    self._change(line, file)
                    continue
                try:
                    reply = self._answer(message)
                except sqlite3.Error as error:
                    reply = {"problem": "sql", "why": str(error)}
                except (KeyError, TypeError, ValueError) as error:
                    reply = {"problem": "message", "why": f"{type(error).__name__}: {error}"}
                send(file, reply)
        except (OSError, ValueError):
            pass                                    # gone
        finally:
            self._open.discard(line)
            file.close()
            line.close()

    def _change(self, line, file) -> None:
        """One change, start to finish. Anything but a clean save undoes all of it."""
        if not self._turn.acquire(timeout=TURN):
            send(file, {"problem": "busy", "why": "Too many changes at once"})
            return
        try:
            line.settimeout(QUIET)
            with self.memory.change() as db:
                send(file, {"now": time.time()})
                while True:
                    message = receive(file)
                    if message.get("do") == "save":
                        db.execute("INSERT INTO saves VALUES(?,1,?)", (str(message["id"]), time.time()))
                        break
                    if message.get("do") != "sql":
                        raise ConnectionError("Only sql or save may follow begin")
                    try:
                        db.set_authorizer(_only(WRITES))
                        reply = _run(db, message)
                    except sqlite3.Error as error:
                        reply = {"problem": "sql", "why": str(error)}
                    finally:
                        db.set_authorizer(None)
                    send(file, reply)
        finally:
            self._turn.release()
        line.settimeout(None)
        send(file, {"saved": True})

    def _answer(self, m: dict[str, Any]) -> dict[str, Any]:
        do = m.get("do")
        if do == "rows":
            db = sqlite3.connect(self.memory.file, timeout=TURN)
            db.row_factory = sqlite3.Row
            try:
                db.set_authorizer(_only(READS))
                return _run(db, m)
            finally:
                db.close()
        if do == "saved":
            with self._turn, self.memory.change() as db:
                # If it wasn't saved, take its number, so a late save can't succeed after we said no.
                db.execute("INSERT OR IGNORE INTO saves VALUES(?,0,?)", (str(m["id"]), time.time()))
                return {"saved": bool(db.execute("SELECT saved FROM saves WHERE id=?", (str(m["id"]),)).fetchone()[0])}
        if do == "record":
            entries = [LedgerEntry.from_dict(e) for e in m["entries"]]
            if callable(getattr(self.ledger, "append_many", None)):
                return {"entries": [e.to_dict() for e in self.ledger.append_many(entries)]}
            drafts = Together(self.ledger)
            with drafts.batch():
                for entry in entries:
                    drafts.append(entry)
            ids = {e.entry_id for e in entries}
            return {"entries": [e.to_dict() for e in self.ledger.all_entries() if e.entry_id in ids]}
        if do == "entries":
            page = []
            for entry in self.ledger.all_entries():
                if entry.sequence > m["after"]:
                    page.append(entry.to_dict())
                    if len(page) == PAGE:
                        break
            return {"entries": page}
        if do == "last":
            last = self.ledger.last_entry()
            return {"entry": last and last.to_dict()}
        if do == "send":
            self.post.send(m["to"], unpack(m["letter"]))
            return {}
        if do == "letters":
            return {"letters": [pack(x) for x in self.post.letters(m["name"])]}
        if do == "remove":
            self.post.remove(m["name"], unpack(m["letter"]))
            return {}
        raise ValueError(f"The hub can't do {do!r}")


def _run(db: sqlite3.Connection, m: dict[str, Any]) -> dict[str, Any]:
    found = db.execute(m["sql"], m["args"])
    rows = found.fetchall()
    return {"names": [d[0] for d in found.description or ()], "rows": [list(r) for r in rows], "count": found.rowcount}


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="signals-hub", description="Keeps a Signals Cluster's shared memory, ledger and post.")
    what = parser.add_subparsers(dest="what", required=True)
    what.add_parser("key", help="make a key")
    run = what.add_parser("run", help="start the hub")
    run.add_argument("rules")
    run.add_argument("--name", required=True)
    run.add_argument("--state", required=True)
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=7600)
    run.add_argument("--cert")
    run.add_argument("--cert-key")
    given = parser.parse_args(args)
    if given.what == "key":
        print(secrets.token_urlsafe(32))
        return 0
    try:
        hub = Hub(given.name, rules=given.rules, state=given.state, key=os.environ.get("SIGNALS_HUB_KEY", ""), host=given.host,
                  port=given.port, cert=given.cert, cert_key=given.cert_key)
    except (RuleProblem, ValueError, OSError) as error:
        print(f"The hub can't start. {error}")
        return 1
    print(f"The hub for {hub.name} is at {hub.address}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        hub.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
