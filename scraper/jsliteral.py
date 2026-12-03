"""Read JavaScript object literals embedded in server-rendered pages, without running any code.

Ashley's product page embeds its data as JavaScript, for example:

    inventory:{status:"LIMITED_STOCK",sku:"3200538",zipCode:"75201",
               deliveryMessage:"Delivers within 1 to 2 weeks",whiteGlove:false,quantity:2}

That is not JSON (keys are unquoted; values such as `void 0` or `kit.defer(5)` appear),
so json.loads cannot read it. This parser understands literals only: objects, arrays,
strings, numbers, true/false/null. Anything else (identifiers, calls, `void 0`) becomes None.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

_NUMBER = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_CONSTANTS = {"true": True, "false": False, "null": None, "undefined": None}


class JSLiteralError(ValueError):
    pass


class _Parser:
    def __init__(self, text: str, pos: int = 0) -> None:
        self.s = text
        self.i = pos
        self.n = len(text)

    # -- helpers
    def _skip_ws(self) -> None:
        while self.i < self.n and self.s[self.i].isspace():
            self.i += 1

    def _peek(self) -> str:
        self._skip_ws()
        return self.s[self.i] if self.i < self.n else ""

    def _expect(self, ch: str) -> None:
        if self._peek() != ch:
            raise JSLiteralError(f"expected {ch!r} at offset {self.i}, found {self.s[self.i:self.i + 20]!r}")
        self.i += 1

    def _ident(self) -> str:
        self._skip_ws()
        m = _IDENT.match(self.s, self.i)
        if not m:
            raise JSLiteralError(f"unexpected text at offset {self.i}: {self.s[self.i:self.i + 20]!r}")
        self.i = m.end()
        return m.group()

    def _skip_balanced(self, open_ch: str, close_ch: str) -> None:
        depth = 0
        while self.i < self.n:
            ch = self.s[self.i]
            if ch in "\"'`":
                self._string()
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    self.i += 1
                    return
            self.i += 1
        raise JSLiteralError("unbalanced brackets")

    # -- grammar
    def value(self) -> Any:
        ch = self._peek()
        if ch == "{":
            return self._object()
        if ch == "[":
            return self._array()
        if ch in "\"'`":
            return self._string()
        if ch == "-" or ch == "." or ch.isdigit():
            return self._number()
        return self._expression()

    def _object(self) -> dict:
        self._expect("{")
        out: dict[str, Any] = {}
        while True:
            ch = self._peek()
            if ch == "}":
                self.i += 1
                return out
            if ch in "\"'":
                key = self._string()
            elif ch.isdigit():
                key = str(self._number())
            else:
                key = self._ident()
            self._expect(":")
            out[key] = self.value()
            ch = self._peek()
            if ch == ",":
                self.i += 1
            elif ch != "}":
                raise JSLiteralError(f"expected ',' or '}}' at offset {self.i}")

    def _array(self) -> list:
        self._expect("[")
        out: list[Any] = []
        while True:
            ch = self._peek()
            if ch == "]":
                self.i += 1
                return out
            out.append(self.value())
            ch = self._peek()
            if ch == ",":
                self.i += 1
            elif ch != "]":
                raise JSLiteralError(f"expected ',' or ']' at offset {self.i}")

    def _string(self) -> str:
        quote = self.s[self.i]
        j = self.i + 1
        while j < self.n:
            ch = self.s[j]
            if ch == "\\":
                j += 2
                continue
            if ch == quote:
                break
            j += 1
        else:
            raise JSLiteralError("unterminated string")
        raw = self.s[self.i + 1 : j]
        self.i = j + 1
        if quote != '"':
            raw = raw.replace("\\" + quote, quote).replace('"', '\\"')
        try:
            return json.loads(f'"{raw}"', strict=False)
        except json.JSONDecodeError:
            return raw

    def _number(self) -> int | float:
        self._skip_ws()
        m = _NUMBER.match(self.s, self.i)
        if not m:
            raise JSLiteralError(f"bad number at offset {self.i}")
        self.i = m.end()
        text = m.group()
        return float(text) if any(c in text for c in ".eE") else int(text)

    def _expression(self) -> Any:
        word = self._ident()
        if word in _CONSTANTS:
            return _CONSTANTS[word]
        if word == "NaN":
            return None
        if word == "Infinity":
            return float("inf")
        if word in ("void", "new"):
            self.value()  # `void 0`, `new Date(...)`: consume the operand, keep no value
            return None
        # identifier / member access / call, e.g. __sveltekit_x.defer(5): not data
        while True:
            ch = self._peek()
            if ch == ".":
                self.i += 1
                self._ident()
            elif ch == "(":
                self._skip_balanced("(", ")")
            elif ch == "[":
                self._skip_balanced("[", "]")
            else:
                return None


def parse_js_object(text: str, start: int = 0) -> Any:
    """Parse the literal that starts at `start` (skipping leading whitespace)."""
    return _Parser(text, start).value()


def find_js_objects(text: str, key: str) -> Iterator[dict]:
    """Yield every object literal assigned to `key` (as in `key:{...}`) that parses cleanly."""
    for match in re.finditer(r"(?<![\w$])" + re.escape(key) + r"\s*:\s*(?=\{)", text):
        try:
            value = parse_js_object(text, match.end())
        except JSLiteralError:
            continue
        if isinstance(value, dict):
            yield value
