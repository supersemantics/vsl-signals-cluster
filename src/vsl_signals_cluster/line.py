"""How an agent's machine talks to the hub.

HubMemory, HubLedger and HubPost stand in for the memory, ledger and post a
Node normally keeps in a folder. The hub does the same work with the real ones.

If the hub can't be reached, nothing is decided and nothing happens. Agents
never carry on with limits they can't see.
"""
from __future__ import annotations

import json
import socket
import sqlite3
import ssl
import threading
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from vsl_core.ledger import LedgerEntry
from vsl_signals_node.memory import pack, unpack

LONGEST = 64 * 1024 * 1024                          # bytes in one message
LOCAL = ("127.0.0.1", "::1", "localhost")


class HubGone(ConnectionError):
    """The hub can't be reached. This change was not saved.

    If an action was under way, its result isn't known yet. When the hub is
    back, call `resume()`, as after a crash.
    """


class RulesChanged(RuntimeError):
    """The hub has new rules. Start this program again to work under them."""


class Refused(RuntimeError):
    """The hub understood and said no."""


def send(file, message: Mapping[str, Any]) -> None:
    file.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
    file.flush()


def receive(file) -> dict[str, Any]:
    line = file.readline(LONGEST + 1)
    if not line.endswith(b"\n") or len(line) > LONGEST:
        raise ConnectionError("The connection ended")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ConnectionError("That is not a message")
    return message


class Row(tuple):
    """Reads like the rows a Node gets from its own memory."""

    def __new__(cls, names: Sequence[str], values: Sequence[Any]):
        row = super().__new__(cls, values)
        row._names = names
        return row

    def keys(self) -> list[str]:
        return list(self._names)

    def __getitem__(self, which):
        return super().__getitem__(self._names.index(which) if isinstance(which, str) else which)


class Found:
    def __init__(self, reply: Mapping[str, Any]):
        self._rows = [Row(reply["names"], r) for r in reply["rows"]]
        self.rowcount = reply["count"]
        self._left = iter(self._rows)

    def fetchone(self) -> Row | None:
        return next(self._left, None)

    def fetchall(self) -> list[Row]:
        return list(self._left)

    def __iter__(self) -> Iterator[Row]:
        return self._left


class _Line:
    """One open connection."""

    def __init__(self, to: Connection):
        plain = socket.create_connection((to.host, to.port), timeout=10)
        try:
            plain.settimeout(120)                   # longer than anyone waits their turn at the hub
            plain.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.socket = to.tls.wrap_socket(plain, server_hostname=to.host) if to.tls else plain
            self.file = self.socket.makefile("rwb")
            self.hello = self.ask({"key": to.key, "rules": to.rules_seen})
        except BaseException:
            plain.close()
            raise

    def ask(self, message: Mapping[str, Any]) -> dict[str, Any]:
        send(self.file, message)
        reply = receive(self.file)
        problem = reply.get("problem")
        if problem == "rules":
            raise RulesChanged("The hub has new rules. Start this program again to work under them")
        if problem == "sql":
            raise sqlite3.DatabaseError(reply["why"])
        if problem:
            raise Refused(reply["why"])
        return reply

    def close(self) -> None:
        for thing in (getattr(self, "file", None), getattr(self, "socket", None)):
            try:
                thing.close()
            except (OSError, AttributeError):
                pass


class Connection:
    """The way to one hub. Lines are kept open and used again."""

    def __init__(self, address: str, key: str, ca: str | None = None, patience: float = 20):
        host, _, port = address.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError('The hub\'s address should look like "hub.example.com:7600"')
        self.host, self.port, self.key, self.patience = host.strip("[]"), int(port), key, patience
        if ca is None and self.host not in LOCAL:
            raise ValueError("A hub on another machine needs its certificate: ca=\"hub.pem\"")
        self.tls = ssl.create_default_context(cafile=ca) if ca else None
        self.rules_seen: str | None = None
        self._free: list[_Line] = []
        self._lock = threading.Lock()
        self._ahead = 0.0
        hello = self.again(lambda line: line.hello)
        self.name, self.rules, self.rules_seen = hello["name"], hello["rules"], hello["fingerprint"]

    def _heard(self, reply: Mapping[str, Any]) -> None:
        if "now" in reply:
            self._ahead = reply["now"] - time.time()

    def clock(self) -> float:
        """The hub's time, so a limit "within 1 day" means the same on every machine."""
        return time.time() + self._ahead

    @contextmanager
    def line(self) -> Iterator[_Line]:
        """A line of our own for a moment. A line that failed is never used again."""
        with self._lock:
            line = self._free.pop() if self._free else None
        line = line or _Line(self)
        self._heard(line.hello)
        try:
            yield line
        except (sqlite3.DatabaseError, Refused):
            self._keep(line)
            raise
        except BaseException:
            line.close()
            raise
        self._keep(line)

    def _keep(self, line: _Line) -> None:
        line.hello = {}
        with self._lock:
            self._free.append(line)

    def _forget(self) -> None:
        with self._lock:
            lines, self._free = self._free, []
        for line in lines:
            line.close()

    def again(self, do) -> Any:
        """Only for what may safely be done twice."""
        give_up, wait = time.monotonic() + self.patience, 0.05
        while True:
            try:
                with self.line() as line:
                    return do(line)
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, ValueError) as error:
                self._forget()                      # the others went the same way
                if time.monotonic() > give_up:
                    raise HubGone("The hub can't be reached, so nothing was decided") from error
                time.sleep(wait)
                wait = min(1.0, wait * 2)

    def ask(self, message: Mapping[str, Any]) -> dict[str, Any]:
        return self.again(lambda line: line.ask(message))

    def close(self) -> None:
        self._forget()


class _Change:
    def __init__(self, line: _Line):
        self._line = line

    def execute(self, sql: str, args: Sequence[Any] = ()) -> Found:
        try:
            return Found(self._line.ask({"do": "sql", "sql": sql, "args": list(args)}))
        except (OSError, ValueError) as error:
            raise HubGone("The hub was lost, so this change was not saved") from error


class HubMemory:
    """The same as a Node's own memory, kept at the hub."""

    def __init__(self, hub: Connection):
        self.hub = hub

    def rows(self, sql: str, *args: Any) -> list[Row]:
        return Found(self.hub.ask({"do": "rows", "sql": sql, "args": list(args)})).fetchall()

    @contextmanager
    def change(self) -> Iterator[_Change]:
        """One all-or-nothing change. Everyone else, on every machine, waits for it."""
        line = self._begin()
        number = uuid.uuid4().hex
        try:
            yield _Change(line)
        except BaseException:
            line.close()                            # the hub undoes a change whose line is gone
            raise
        try:
            line.ask({"do": "save", "id": number})
        except (OSError, ValueError):
            line.close()
            # Saved, or not? Ask. If it wasn't, the hub makes sure it never will be.
            if not self.hub.ask({"do": "saved", "id": number})["saved"]:
                raise HubGone("The hub was lost, so this change was not saved") from None
        except BaseException:
            line.close()
            raise
        else:
            self.hub._keep(line)

    def _begin(self) -> _Line:
        def begin(line: _Line) -> _Line:
            self.hub._heard(line.ask({"do": "begin"}))
            return line

        give_up, wait = time.monotonic() + self.hub.patience, 0.05
        while True:
            line = None
            try:
                with self.hub._lock:
                    line = self.hub._free.pop() if self.hub._free else None
                line = line or _Line(self.hub)
                return begin(line)
            except (OSError, ValueError, Refused) as error:
                if line:
                    line.close()
                self.hub._forget()
                if time.monotonic() > give_up:
                    raise HubGone("The hub can't be reached, so nothing was decided") from error
                time.sleep(wait)
                wait = min(1.0, wait * 2)
            except BaseException:
                if line:
                    line.close()
                raise


class HubLedger:
    """A VSL-Core ledger store. The hub seals each entry and keeps the only copy."""

    def __init__(self, hub: Connection):
        self.hub = hub

    def append(self, entry: LedgerEntry) -> LedgerEntry:
        return self.append_many([entry])[0]

    def append_many(self, entries: Sequence[LedgerEntry]) -> list[LedgerEntry]:
        # Not tried twice: it might be written twice. The change it belongs to is undone instead.
        try:
            with self.hub.line() as line:
                reply = line.ask({"do": "record", "entries": [e.to_dict() for e in entries]})
        except (OSError, ValueError) as error:
            raise HubGone("The hub was lost, so this change was not saved") from error
        return [LedgerEntry.from_dict(e) for e in reply["entries"]]

    def all_entries(self) -> Iterator[LedgerEntry]:
        after = -1
        while True:
            page = self.hub.ask({"do": "entries", "after": after})["entries"]
            if not page:
                return
            yield from map(LedgerEntry.from_dict, page)
            after = page[-1]["sequence"]

    def entries_for_identity(self, identity_key: str) -> Iterator[LedgerEntry]:
        return (e for e in self.all_entries() if e.identity_key == identity_key)

    def last_entry(self) -> LedgerEntry | None:
        last = self.hub.ask({"do": "last"})["entry"]
        return last and LedgerEntry.from_dict(last)


class HubPost:
    """Letters between agents, kept at the hub."""

    def __init__(self, hub: Connection):
        self.hub = hub

    def send(self, to: str, letter: dict[str, Any]) -> None:
        self.hub.ask({"do": "send", "to": to, "letter": pack(letter)})

    def letters(self, name: str) -> list[dict[str, Any]]:
        return [unpack(x) for x in self.hub.ask({"do": "letters", "name": name})["letters"]]

    def remove(self, name: str, letter: dict[str, Any]) -> None:
        self.hub.ask({"do": "remove", "name": name, "letter": pack(letter)})
