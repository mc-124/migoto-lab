"""Small, side-effect-free evaluator for the expression subset used by MOD INIs.

This is intentionally not Python's ``eval``.  INI files are third-party data and
must never be able to import modules or call host functions.  The supported
syntax covers C-style boolean/comparison/arithmetic operators, hex literals,
3DMigoto variables, namespaced variables and built-in names such as DRAW_TYPE
or ps-t0.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Mapping


class ExpressionError(ValueError):
    pass


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    pos: int


_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<hex>0[xX][0-9a-fA-F]+)
  | (?P<float>(?:\d+\.\d*|\.\d+|\d+[eE][+-]?\d+|\d+\.\d*[eE][+-]?\d+))
  | (?P<int>\d+)
  | (?P<var>\$[A-Za-z_\\][A-Za-z0-9_.\\]*)
  | (?P<slot>(?:ps|vs|gs|hs|ds|cs)-[tucb]?\d+|vb\d+)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_.]*)
  | (?P<op>&&|\|\||//|==|!=|<=|>=|<<|>>|[+\-*/%&|^~!<>(),?:])
    """,
    re.VERBOSE,
)


def tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    pos = 0
    while pos < len(text):
        match = _TOKEN_RE.match(text, pos)
        if not match:
            raise ExpressionError(f"无法解析表达式，位置 {pos}: {text[pos:pos + 24]!r}")
        kind = match.lastgroup or ""
        value = match.group(0)
        pos = match.end()
        if kind != "ws":
            tokens.append(Token(kind, value, match.start()))
    tokens.append(Token("eof", "", len(text)))
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = tokenize(text)
        self.index = 0

    def peek(self, value: str | None = None) -> Token | bool:
        token = self.tokens[self.index]
        if value is None:
            return token
        return token.value.lower() == value.lower()

    def take(self, value: str | None = None) -> Token:
        token = self.tokens[self.index]
        if value is not None and token.value.lower() != value.lower():
            raise ExpressionError(f"位置 {token.pos} 期望 {value!r}，实际 {token.value!r}")
        self.index += 1
        return token

    def parse(self) -> Any:
        if self.peek().kind == "eof":
            return ("lit", 1)
        node = self.parse_ternary()
        if self.peek().kind != "eof":
            token = self.peek()
            raise ExpressionError(f"位置 {token.pos} 多余内容 {token.value!r}")
        return node

    def parse_ternary(self) -> Any:
        node = self.parse_or()
        if self.peek("?"):
            self.take("?")
            yes = self.parse_ternary()
            self.take(":")
            no = self.parse_ternary()
            return ("ternary", node, yes, no)
        return node

    def parse_or(self) -> Any:
        node = self.parse_and()
        while self.peek("||"):
            self.take()
            node = ("bin", "||", node, self.parse_and())
        return node

    def parse_and(self) -> Any:
        node = self.parse_bitor()
        while self.peek("&&"):
            self.take()
            node = ("bin", "&&", node, self.parse_bitor())
        return node

    def parse_bitor(self) -> Any:
        node = self.parse_bitxor()
        while self.peek("|"):
            op = self.take().value
            node = ("bin", op, node, self.parse_bitxor())
        return node

    def parse_bitxor(self) -> Any:
        node = self.parse_bitand()
        while self.peek("^"):
            op = self.take().value
            node = ("bin", op, node, self.parse_bitand())
        return node

    def parse_bitand(self) -> Any:
        node = self.parse_equality()
        while self.peek("&"):
            op = self.take().value
            node = ("bin", op, node, self.parse_equality())
        return node

    def parse_equality(self) -> Any:
        node = self.parse_relational()
        while self.peek().value in ("==", "!="):
            op = self.take().value
            node = ("bin", op, node, self.parse_relational())
        return node

    def parse_relational(self) -> Any:
        node = self.parse_shift()
        while self.peek().value in ("<", "<=", ">", ">="):
            op = self.take().value
            node = ("bin", op, node, self.parse_shift())
        return node

    def parse_shift(self) -> Any:
        node = self.parse_add()
        while self.peek().value in ("<<", ">>"):
            op = self.take().value
            node = ("bin", op, node, self.parse_add())
        return node

    def parse_add(self) -> Any:
        node = self.parse_mul()
        while self.peek().value in ("+", "-"):
            op = self.take().value
            node = ("bin", op, node, self.parse_mul())
        return node

    def parse_mul(self) -> Any:
        node = self.parse_unary()
        while self.peek().value in ("*", "/", "//", "%"):
            op = self.take().value
            node = ("bin", op, node, self.parse_unary())
        return node

    def parse_unary(self) -> Any:
        if self.peek().value in ("!", "~", "-", "+"):
            op = self.take().value
            return ("unary", op, self.parse_unary())
        return self.parse_primary()

    def parse_primary(self) -> Any:
        token = self.peek()
        if token.kind in ("int", "hex"):
            self.take()
            return ("lit", int(token.value, 0))
        if token.kind == "float":
            self.take()
            return ("lit", float(token.value))
        if token.kind in ("var", "slot", "ident"):
            self.take()
            name = token.value.lower()
            if name == "true":
                return ("lit", 1)
            if name == "false":
                return ("lit", 0)
            if name.startswith("$"):
                return ("var", name)
            return ("builtin", name)
        if token.value == "(":
            self.take("(")
            node = self.parse_ternary()
            self.take(")")
            return node
        raise ExpressionError(f"位置 {token.pos} 不支持的表达式符号 {token.value!r}")


def parse_expression(text: str) -> Any:
    return _Parser(text.strip()).parse()


@dataclass
class ExpressionScope:
    """Variable and built-in lookup used by both conditions and assignments."""

    variables: Mapping[str, float | int]
    builtins: Mapping[str, float | int] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.builtins is None:
            self.builtins = {}

    def lookup(self, name: str) -> float | int:
        name = normalize_variable_name(name)
        if name in self.builtins:
            return self.builtins[name]
        if name in self.variables:
            return self.variables[name]
        # 3DMigoto variable names are case-insensitive.
        for key, value in self.variables.items():
            if key.lower() == name:
                return value
        return 0


def normalize_variable_name(name: str) -> str:
    """Return the canonical lower-case name used by the offline runtime."""
    name = name.strip()
    if name.startswith("$"):
        return "$" + name[1:].lower()
    return name.lower()


_UNRESOLVED = "builtin_scope"


def evaluate_ast(node: Any, scope: ExpressionScope) -> float | int:
    kind = node[0]
    if kind == "lit":
        return node[1]
    if kind == "var":
        return scope.lookup(node[1])
    if kind == "builtin":
        return scope.lookup(node[1])
    if kind == "unary":
        op, value = node[1], evaluate_ast(node[2], scope)
        if op == "!":
            return 0 if value else 1
        if op == "~":
            return ~_as_int(value)
        if op == "-":
            return -value
        return +value
    if kind == "ternary":
        return evaluate_ast(node[2], scope) if evaluate_ast(node[1], scope) else evaluate_ast(node[3], scope)
    if kind == "bin":
        op = node[1]
        if op == "&&":
            return 1 if evaluate_ast(node[2], scope) and evaluate_ast(node[3], scope) else 0
        if op == "||":
            return 1 if evaluate_ast(node[2], scope) or evaluate_ast(node[3], scope) else 0
        left = evaluate_ast(node[2], scope)
        right = evaluate_ast(node[3], scope)
        if op == "+":
            return left + right
        if op == "-":
            return left - right
        if op == "*":
            return left * right
        if op == "/":
            return left / right if right != 0 else 0
        if op == "//":
            return math.floor(left / right) if right != 0 else 0
        if op == "%":
            return left % right if right != 0 else 0
        if op in ("==", "!=", "<", "<=", ">", ">="):
            result = {
                "==": left == right,
                "!=": left != right,
                "<": left < right,
                "<=": left <= right,
                ">": left > right,
                ">=": left >= right,
            }[op]
            return 1 if result else 0
        a, b = _as_int(left), _as_int(right)
        if op == "&":
            return a & b
        if op == "|":
            return a | b
        if op == "^":
            return a ^ b
        if op == "<<":
            return a << max(0, min(b, 31))
        if op == ">>":
            return a >> max(0, min(b, 31))
    raise ExpressionError(f"未知 AST 节点 {kind!r}")


def _as_int(value: float | int) -> int:
    return int(value) & 0xFFFFFFFF if value < 0 else int(value)


def evaluate_expression(text: str, variables: Mapping[str, float | int], builtins: Mapping[str, float | int] | None = None) -> float | int:
    """Evaluate an expression; malformed third-party INI expressions yield zero."""
    try:
        return evaluate_ast(parse_expression(text), ExpressionScope(variables, builtins or {}))
    except (ExpressionError, ArithmeticError, ValueError, TypeError):
        return 0


def evaluate_condition(text: str, variables: Mapping[str, float | int], builtins: Mapping[str, float | int] | None = None) -> bool:
    text = text.strip()
    if not text:
        return True
    return bool(evaluate_expression(text, variables, builtins))


def referenced_names(text: str) -> tuple[set[str], set[str]]:
    """Return (variables, builtins) mentioned by an expression, for diagnostics."""
    vars_: set[str] = set()
    builtins: set[str] = set()
    try:
        tokens = tokenize(text)
    except ExpressionError:
        return vars_, builtins
    for token in tokens:
        if token.kind == "var":
            vars_.add(normalize_variable_name(token.value))
        elif token.kind == "slot":
            builtins.add(token.value.lower())
        elif token.kind == "ident" and token.value.lower() not in ("true", "false"):
            # Function-less identifiers are built-ins in 3DMigoto expressions.
            builtins.add(token.value.lower())
    return vars_, builtins
