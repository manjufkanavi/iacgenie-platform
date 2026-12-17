# SPDX-License-Identifier: MPL-2.0
"""Shared SQLAlchemy Row-shape fakes for row-mapping tolerance tests (kanban T14).

WHY this module exists: the row-mapping defect class (bare ``isinstance(mapping,
dict)`` gates missing ``sqlalchemy.engine.Row``) is fixed at ~14 local copies of
the same tolerance ladder, and every copy needs the SAME faithful fake to prove
the fix. Duplicating the fakes inline into ~10 test files was the pre-T14 pattern
(``test_drift_api.py`` copied them first); at this breadth a shared helper module
is the anti-sprawl choice.

Faithfulness contract (sqlalchemy 2.0.36, verified):
- ``RowMapping`` subclasses ``typing.Mapping`` — it is NOT a ``dict``, so a bare
  ``isinstance(mapping, dict)`` gate misses it even though ``.get(col)`` reads by
  name. We expose the FULL Mapping surface (keys/get/__getitem__/__iter__/
  __contains__) because all-columns mappers consume it via ``dict(mapping)``.
- ``Row`` itself has NO callable ``keys()``, is not a dict, and is neither list
  nor tuple (it is an ``abc.Sequence``). The ABSENCE of ``Row.keys()`` is what
  makes the column-projecting tests RED pre-fix — do not "helpfully" add it.
"""

from typing import Any, Dict


class _RowMapping:
    """Stands in for SQLAlchemy's ``RowMapping`` — a mapping that is NOT a dict."""

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)

    def keys(self):
        return self._data.keys()

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __iter__(self):
        return iter(self._data)

    def __contains__(self, key: str) -> bool:
        return key in self._data


class _Row:
    """Stands in for ``sqlalchemy.engine.Row``: non-dict ``_mapping``, no
    callable ``keys()``, neither dict nor list/tuple.

    ``__getitem__`` takes int (positional) or str (by key); ``__iter__`` walks
    the values (Row is a Sequence); ``__str__`` is the tuple-ish ``"(value,)"``
    that leaked into UUID binds when the mapping branch was missed.
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)
        self._mapping = _RowMapping(self._data)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self._data.values())[key]
        return self._data.get(key)

    def __iter__(self):
        return iter(self._data.values())

    def __len__(self) -> int:
        return len(self._data)

    def __str__(self) -> str:
        values = ", ".join(repr(value) for value in self._data.values())
        return f"({values},)"
