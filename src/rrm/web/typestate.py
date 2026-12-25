"""What the state machines share: a stored row whose class says which state it is in.

A class has only the methods that are legal in its state, so the type checker finds a wrong step. Each method reads the
row again inside its transaction and raises `WrongState` when somebody else moved it since it was loaded.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, Iterator

from .db import WebDB

Row = dict[str, Any]


class NotFound(LookupError):
    pass


class WrongState(ValueError):
    """The row is not in a state that allows this change."""


@dataclass(frozen=True)
class Stored:
    db: WebDB
    row: Row
    table: ClassVar[str]
    what: ClassVar[str]
    status: ClassVar[str] = ""

    @property
    def id(self) -> int:
        return self.row["id"]

    @staticmethod
    def _state(row: Row) -> str:
        return row["status"]

    def _read(self) -> Row | None:
        return self.db.one(f"SELECT * FROM {self.table} WHERE id=?", (self.id,))

    @contextmanager
    def _current(self, *also: str) -> Iterator[Row]:
        """The row as it is now, locked until the block ends; it must still be in this state (or in one of `also`)."""
        with self.db.tx():
            row = self._read()
            if not row:
                raise NotFound(f"{self.what} not found")
            state = self._state(row)
            if state not in (self.status, *also):
                raise WrongState(f"{self.what} is {state}, no longer {self.status}")
            yield row

    def _write(self, **columns: Any) -> Row:
        self.db.x(f"UPDATE {self.table} SET {', '.join(f'{c}=?' for c in columns)} WHERE id=?", (*columns.values(), self.id))
        return self._read()  # type: ignore[return-value]
