# SPDX-License-Identifier: MPL-2.0
"""The ``filter`` query language (RFC 7644 §3.4.2.2) - parser and matcher.

SUPPORTED SUBSET (deliberate, and stated in the module docs of
:data:`~platform.docs.SCIM-PROVISIONING`)
------------------------------------------------------------------------------
    filterExpr  ::= comparison | compound | "(" filterExpr ")"
    compound    ::= term (("and" | "or") term)*        -- left-assoc, no precedence games
    term        ::= ["not"] factor
    factor      ::= "(" filterExpr ")" | comparison
    comparison  ::= '"' attrPath '"' SPACE op SPACE '"' value '"'
    op          ::= eq | ne | co | sw | ew | gt | ge | lt | le

Keywords are case-insensitive (``UserName eq "a@b"`` works), string comparisons
are CASE-INSENSITIVE (every mainstream connector relies on it), and a
comparison matches when ANY value of a MULTI-VALUED attribute satisfies it -
``emails.value eq "..."`` therefore finds the work address wherever it sits in
the array.

Deliberately REFUSED with 400 ``invalidFilter``:
* an unsupported comparator (``pr`` presence tests, ``dt`` date ranges) - the
  platform stores no such dimensions, and answering "no match" would hide a
  connector bug behind an empty list;
* malformed syntax (unbalanced quote/parenthesis, missing operand).

Deliberately IGNORED (condition dropped, everything else still applies):
* an UNKNOWN ATTRIBUTE PATH. IdPs sprinkle vendor attributes (``memberOf``,
  ``entitlements``) into filters; failing the whole query would break a sync
  over a field we never claimed to store. Ignored conditions are logged at
  DEBUG so an operator can see WHY a filter seemed inert.

PARSE-TIME SAFETY: the parser produces tuples only - never eval, never regex
against user input reaching SQL. Values travel as bind parameters downstream.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from scim.errors import ScimApiError, err_invalid_filter
from scim.protocol import as_boolean

logger = logging.getLogger(__name__)

#: Comparison operators understood by this surface.
COMPARATORS: tuple[str, ...] = ("eq", "ne", "co", "sw", "ew", "gt", "ge", "lt", "le")

_KEYWORDS = frozenset({"and", "or", "not"})

_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<lparen>\()
      | (?P<rparen>\))
      | "(?P<dquoted>(?:[^"\\]|\\.)*)"
      | (?P<bare>[^\s()"]+)
    )""",
    re.VERBOSE,
)

# ---------------------------------------------------------------------------
# AST - plain tuples so repr/debugging stays readable in a traceback
# ---------------------------------------------------------------------------

FilterNode = Any  # ('cmp', path, op, value) | ('and'|'or', [node,...]) | ('not', node)


class _Lexer:
    def __init__(self, expression: str) -> None:
        self.expression = expression
        self.pos = 0

    def tokens(self) -> Iterator[tuple[str, str]]:
        pos = self.pos
        source = self.expression
        while pos < len(source):
            match = _TOKEN_RE.match(source, pos)
            if match is None:
                raise err_invalid_filter(f"unexpected character near {source[pos:] !r}")
            pos = match.end()
            if match.group("dquoted") is not None:
                yield "string", _unescape(match.group("dquoted"))
            elif match.group("bare") is not None:
                yield "bare", match.group("bare")
            elif match.group("lparen") is not None:
                yield "lparen", "("
            else:
                yield "rparen", ")"
        self.pos = pos


def _unescape(raw: str) -> str:
    """Resolve the ``\\"`` / ``\\\\`` escapes RFC 7644 §3.4.2.2 allows."""
    out: list[str] = []
    iterator = iter(raw)
    for char in iterator:
        if char == "\\":
            nxt = next(iterator, "")
            out.append(nxt)
        else:
            out.append(char)
    return "".join(out)


class _Parser:
    """Recursive-descent parser over the lexer's token stream."""

    def __init__(self, tokens: Sequence[tuple[str, str]]) -> None:
        self.tokens = list(tokens)
        self.index = 0

    # -- cursor -------------------------------------------------------------
    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def advance(self) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise err_invalid_filter("unexpected end of filter expression")
        self.index += 1
        return token

    def expect_keyword(self, keyword: str) -> None:
        kind, value = self.advance()
        if kind != "bare" or value.lower() != keyword:
            raise err_invalid_filter(f"expected '{keyword}'")

    # -- grammar ------------------------------------------------------------
    def parse(self) -> FilterNode:
        node = self.parse_expression()
        leftover = self.peek()
        if leftover is not None:
            raise err_invalid_filter(f"trailing input at token {leftover[1]!r}")
        return node

    def parse_expression(self) -> FilterNode:
        """Fold ``term ((and|or) term)*`` LEFT-associatively.

        Left associativity is sufficient because ``and``/``or`` are associative:
        ``a and b and c`` and ``(a and b) and c`` select identical sets, and the
        nested shape keeps the evaluator trivial.
        """
        node = self.parse_term()
        while True:
            token = self.peek()
            if token is None or token[0] != "bare" or token[1].lower() not in ("and", "or"):
                return node
            joiner = token[1].lower()
            self.advance()
            node = (joiner, [node, self.parse_term()])

    def parse_term(self) -> FilterNode:
        token = self.peek()
        if token is not None and token[0] == "bare" and token[1].lower() == "not":
            self.advance()
            return ("not", self.parse_factor())
        return self.parse_factor()

    def parse_factor(self) -> FilterNode:
        token = self.peek()
        if token is None:
            raise err_invalid_filter("unexpected end of filter expression")
        if token[0] == "lparen":
            self.advance()
            node = self.parse_expression()
            closing = self.peek()
            if closing is None or closing[0] != "rparen":
                raise err_invalid_filter("missing closing parenthesis")
            self.advance()
            return node
        return self.parse_comparison()

    def parse_comparison(self) -> FilterNode:
        kind, attribute = self.advance()
        if kind != "string":
            # RFC 7644 quotes the attribute name; several connectors omit the
            # quotes. Accept the shorthand ONLY when a real comparator follows,
            # so ``not``/``and``/``or`` still parse as keywords.
            follower = self.peek()
            tolerated = (
                kind == "bare"
                and attribute.lower() not in _KEYWORDS
                and follower is not None
                and follower[0] == "bare"
                and follower[1].lower() in COMPARATORS
            )
            if not tolerated:
                raise err_invalid_filter(
                    f"attribute name must be double-quoted, got {attribute!r}"
                )
        if not attribute.strip():
            raise err_invalid_filter("attribute name is empty")
        op_token = self.peek()
        if op_token is None or op_token[0] != "bare":
            raise err_invalid_filter(f"missing comparison operator after {attribute!r}")
        operator = op_token[1].lower()
        if operator not in COMPARATORS:
            raise err_invalid_filter(
                f"unsupported comparison operator '{op_token[1]}' "
                f"(supported: {', '.join(COMPARATORS)})"
            )
        self.advance()
        value_kind, value = self.advance()
        if value_kind != "string":
            raise err_invalid_filter(
                f"comparison value must be a double-quoted string, got {value!r}"
            )
        return ("cmp", attribute.strip(), operator, value)


def parse_filter(expression: str | None) -> FilterNode | None:
    """Parse a ``filter`` parameter; ``None`` means "no restriction"."""
    text = (expression or "").strip()
    if not text:
        return None
    try:
        return _Parser(list(_Lexer(text).tokens())).parse()
    except ScimApiError:
        raise
    except RecursionError as exc:  # pathological nesting
        raise err_invalid_filter("filter expression is too deeply nested") from exc


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _numeric(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scalar_compare(operator: str, actual: Any, expected: Any) -> bool:
    """Compare ONE extracted value against the filter's operand."""
    if isinstance(actual, bool) or (
        isinstance(expected, str) and expected.strip().lower() in {"true", "false"}
    ):
        actual_flag = (
            as_boolean(actual, default=bool(actual)) if isinstance(actual, bool) else None
        )
        expected_flag = as_boolean(expected)
        if actual_flag is not None:
            return (
                (actual_flag == expected_flag)
                if operator == "eq"
                else (actual_flag != expected_flag)
            )

    number_actual = _numeric(actual)
    number_expected = _numeric(expected)
    if number_actual is not None and number_expected is not None:
        results = {
            "eq": number_actual == number_expected,
            "ne": number_actual != number_expected,
            "gt": number_actual > number_expected,
            "ge": number_actual >= number_expected,
            "lt": number_actual < number_expected,
            "le": number_actual <= number_expected,
        }
        if operator in results:
            return results[operator]

    left = str(actual if actual is not None else "").casefold()
    right = str(expected if expected is not None else "").casefold()
    if operator == "eq":
        return left == right
    if operator == "ne":
        return left != right
    if operator == "co":
        return bool(right) and right in left
    if operator == "sw":
        return bool(left) and left.startswith(right)
    if operator == "ew":
        return bool(left) and left.endswith(right)
    return False


def _matches_any(operator: str, values: Sequence[Any], expected: Any) -> bool:
    for value in values:
        if _scalar_compare(operator, value, expected):
            return True
    # ``ne`` on an EMPTY multi-value set is true: the attribute holds nothing
    # that contradicts the assertion (standard multi-valued semantics).
    return operator == "ne" and not values


def evaluate(node: FilterNode, values_of: Callable[[str], Sequence[Any] | None]) -> bool:
    """Evaluate a parsed filter against ``values_of(attribute_path)``.

    ``values_of`` returns ``None`` for an attribute this resource KIND does not
    declare - the condition is then IGNORED (see module docstring).
    """
    kind = node[0]
    if kind == "cmp":
        _, path, operator, expected = node
        values = values_of(path)
        if values is None:
            logger.debug("scim.filter: ignoring unknown attribute %r", path)
            return True
        return _matches_any(operator, values, expected)
    if kind == "not":
        return not evaluate(node[1], values_of)
    results = [evaluate(child, values_of) for child in node[1]]
    if kind == "and":
        return all(results)
    if kind == "or":
        return any(results)
    raise err_invalid_filter(f"malformed filter node {kind!r}")


# ---------------------------------------------------------------------------
# Attribute projections - one per resource kind
# ---------------------------------------------------------------------------

Extractor = Callable[[dict[str, Any]], list[Any]]


def _texts(*candidates: Any) -> list[Any]:
    out: list[Any] = []
    for candidate in candidates:
        if candidate is None:
            continue
        if isinstance(candidate, (list, tuple, set)):
            out.extend(item for item in candidate if item is not None)
        else:
            out.append(candidate)
    return out


def _nested(record: dict[str, Any], *path: str) -> Any:
    current: Any = record
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _multivalue_texts(record: dict[str, Any], container: str, key: str) -> list[Any]:
    values = record.get(container)
    if not isinstance(values, (list, tuple)):
        return []
    collected: list[Any] = []
    for entry in values:
        if isinstance(entry, dict):
            picked = entry.get(key)
            if picked is not None:
                collected.append(picked)
        elif entry is not None:
            collected.append(entry)
    return collected


#: Attribute paths understood per resource kind. Paths NOT listed here are
#: ignored by :func:`evaluate` (documented interoperability compromise).
USER_ATTRIBUTES: dict[str, Extractor] = {
    "id": lambda rec: _texts(rec.get("id")),
    "userid": lambda rec: _texts(rec.get("id")),
    "username": lambda rec: _texts(rec.get("userName")),
    "externalsid": lambda rec: _texts(rec.get("externalId")),
    "nickname": lambda rec: _texts(_nested(rec, "name", "nickName")),
    "name.formatted": lambda rec: _texts(_nested(rec, "name", "formatted")),
    "name.givenname": lambda rec: _texts(_nested(rec, "name", "givenName")),
    "name.familyname": lambda rec: _texts(_nested(rec, "name", "familyName")),
    "name.middlename": lambda rec: _texts(_nested(rec, "name", "middleName")),
    "emails.value": lambda rec: _multivalue_texts(rec, "emails", "value"),
    "emails.type": lambda rec: _multivalue_texts(rec, "emails", "type"),
    "emails": lambda rec: _multivalue_texts(rec, "emails", "value"),
    "active": lambda rec: ([rec["active"]] if isinstance(rec.get("active"), bool) else []),
    "groups.value": lambda rec: _multivalue_texts(rec, "groups", "value"),
    "groups.display": lambda rec: _multivalue_texts(rec, "groups", "display"),
    "members.value": lambda rec: _multivalue_texts(rec, "groups", "value"),
}

GROUP_ATTRIBUTES: dict[str, Extractor] = {
    "id": lambda rec: _texts(rec.get("id")),
    "userid": lambda rec: _texts(rec.get("id")),
    "displayname": lambda rec: _texts(rec.get("displayName")),
    "externalsid": lambda rec: _texts(rec.get("externalId")),
    "members.value": lambda rec: _multivalue_texts(rec, "members", "value"),
    "members.display": lambda rec: _multivalue_texts(rec, "members", "display"),
    "emails.value": lambda rec: _multivalue_texts(rec, "members", "value"),
}

ATTRIBUTE_TABLES: dict[str, dict[str, Extractor]] = {
    "User": USER_ATTRIBUTES,
    "Group": GROUP_ATTRIBUTES,
}


def values_extractor(
    resource_kind: str, table: dict[str, Extractor] | None = None
) -> Callable[[dict[str, Any]], Callable[[str], list[Any] | None]]:
    """Build the ``values_of`` callback :func:`evaluate` consumes.

    Attribute paths are matched case-insensitively and whitespace-insensitively
    (connectors emit ``name.givenName``, ``name.GIVENNAME`` and
    ``name. givenName`` interchangeably).
    """
    known = table if table is not None else ATTRIBUTE_TABLES.get(resource_kind, {})

    def lookup(record: dict[str, Any]) -> Callable[[str], list[Any] | None]:
        def values_of(path: str) -> list[Any] | None:
            normalized = re.sub(r"\s+", "", str(path)).casefold()
            extractor = known.get(normalized)
            if extractor is None:
                return None
            return extractor(record)

        return values_of

    return lookup


def matches_filter(
    node: FilterNode | None, record: dict[str, Any], resource_kind: str
) -> bool:
    """Convenience: does ``record`` satisfy ``node``? (``None`` => yes)."""
    if node is None:
        return True
    return evaluate(node, values_extractor(resource_kind)(record))
