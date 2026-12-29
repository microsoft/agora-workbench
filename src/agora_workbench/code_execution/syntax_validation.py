"""Parse and compile with the kernel's grammar without executing submitted code.

This file is also run directly by kernel interpreters, so it must remain
stdlib-only and compatible with Python 3.6+.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path


def _parse_and_compile(code):
    tree = ast.parse(code)
    compile(tree, "<unknown>", "exec", flags=getattr(ast, "PyCF_ALLOW_TOP_LEVEL_AWAIT", 0), dont_inherit=True)
    return tree


def _encode_tree(value):
    if isinstance(value, ast.AST):
        return {
            "node": type(value).__name__,
            "base": "stmt" if isinstance(value, ast.stmt) else "expr" if isinstance(value, ast.expr) else "AST",
            "fields": {name: _encode_tree(field) for name, field in ast.iter_fields(value)},
            "attributes": {name: getattr(value, name) for name in value._attributes if hasattr(value, name)},
        }
    if isinstance(value, list):
        return [_encode_tree(item) for item in value]
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, complex):
        return {"complex": [value.real, value.imag]}
    if value is Ellipsis:
        return {"ellipsis": True}
    return value


def _decode_tree(value):
    if isinstance(value, list):
        return [_decode_tree(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "bytes" in value:
        return bytes.fromhex(value["bytes"])
    if "complex" in value:
        return complex(*value["complex"])
    if "ellipsis" in value:
        return Ellipsis

    fields = {name: _decode_tree(field) for name, field in value["fields"].items()}
    if value["node"] == "arguments":
        fields.setdefault("posonlyargs", [])
    node_type = getattr(ast, value["node"], None)
    if node_type is None:
        # New grammar nodes still expose all children to the policy walker.
        node_type = type(value["node"], (getattr(ast, value["base"]),), {"_fields": tuple(fields)})
    node = node_type(**fields)
    if type(node).__name__ == value["node"]:
        # Include newer fields on existing node types (e.g. type_params).
        node._fields = tuple(fields)
    for name, attribute in value["attributes"].items():
        setattr(node, name, attribute)
    return node


def parse_code(code: str, python_executable=None) -> ast.Module:
    """Return a policy-walkable AST compiled by the configured interpreter."""
    if python_executable is None or str(python_executable) == sys.executable:
        return _parse_and_compile(code)

    result = subprocess.run(
        [str(python_executable), "-I", "-S", str(Path(__file__).resolve())],
        input=code,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    response = json.loads(result.stdout)
    if "error" in response:
        raise SyntaxError(response["error"])
    tree = _decode_tree(response["tree"])
    if not isinstance(tree, ast.Module):
        raise ValueError("Invalid syntax-validation response")
    return tree


if __name__ == "__main__":
    try:
        tree = _parse_and_compile(sys.stdin.buffer.read().decode("utf-8"))
        response = {"tree": _encode_tree(tree)}
    except (SyntaxError, ValueError) as exc:
        response = {"error": str(exc)}
    print(json.dumps(response))
