"""Parse and compile with the kernel's grammar without executing submitted code.

This file is also run directly by kernel interpreters, so it must remain
stdlib-only and compatible with Python 3.6+.
"""

import __future__
import ast
import json
import subprocess
import sys
from pathlib import Path


_VALIDATION_MEMORY_LIMIT_BYTES = 128 * 1024 * 1024


def _limit_validation_memory(budget):
    import resource

    if budget <= 0:
        raise ValueError("Validation memory budget must be positive")
    inherited = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([budget] + [value for value in inherited if value != resource.RLIM_INFINITY])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def _parse_and_compile(code, future_flags=0):
    supported_flags = 0
    for feature in __future__.all_feature_names:
        supported_flags |= getattr(__future__, feature).compiler_flag
    future_flags &= supported_flags
    tree = (
        compile(code, "<unknown>", "exec", flags=ast.PyCF_ONLY_AST | future_flags, dont_inherit=True)
        if future_flags
        else ast.parse(code)
    )
    compile(
        tree,
        "<unknown>",
        "exec",
        flags=future_flags | getattr(ast, "PyCF_ALLOW_TOP_LEVEL_AWAIT", 0),
        dont_inherit=True,
    )
    if tree.body and getattr(tree.body[0], "end_lineno", None) is None:
        _add_legacy_end_locations(tree, code)
    return tree


def _add_legacy_end_locations(tree, code):
    """Recover replacement/prologue spans inside the limited worker on Python 3.6/3.7."""
    import io
    import tokenize

    literals = {}
    for node in ast.walk(tree):
        if type(node).__name__ in ("Str", "Bytes", "Constant") and isinstance(
            getattr(node, "value", getattr(node, "s", None)), (str, bytes)
        ):
            position = (getattr(node, "lineno", None), getattr(node, "col_offset", None))
            literals.setdefault(position, []).append(node)
    statements = {
        (node.lineno, node.col_offset): node for node in tree.body if isinstance(node, (ast.Expr, ast.ImportFrom))
    }
    reader = io.StringIO(code, newline=None)
    lines = reader.readlines()
    reader.seek(0)
    columns = {}

    def byte_position(position):
        line, column = position
        if line > len(lines):
            return position
        previous_column, previous_bytes = columns.get(line, (0, 0))
        if column < previous_column:
            previous_column, previous_bytes = 0, 0
        byte_column = previous_bytes + len(lines[line - 1][previous_column:column].encode("utf-8"))
        columns[line] = (column, byte_column)
        return line, byte_column

    def set_end(nodes, position):
        for node in nodes:
            node.end_lineno, node.end_col_offset = position
            node._attributes = tuple(node._attributes) + tuple(
                name for name in ("end_lineno", "end_col_offset") if name not in node._attributes
            )

    string_start = None
    string_end = None
    statement = None
    statement_end = None
    for token in tokenize.generate_tokens(reader.readline):
        start, end = byte_position(token.start), byte_position(token.end)
        if token.type in (tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", None)):
            if string_start is None:
                string_start = start
            string_end = end
        elif token.type not in (tokenize.NL, tokenize.COMMENT):
            if string_start is not None:
                set_end(literals.get(string_start, ()), string_end)
                string_start = None

        if statement is None:
            statement = statements.get(start)
        if statement is not None:
            if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER) or token.string == ";":
                set_end((statement,), statement_end)
                statement = None
                statement_end = None
            elif token.type not in (tokenize.NL, tokenize.COMMENT):
                statement_end = end

    # Legacy tokenize treats f-strings as one token; use the AST's inner starts.
    missing = [
        (position, nodes) for position, nodes in literals.items() if getattr(nodes[0], "end_lineno", None) is None
    ]
    if not missing:
        return

    import bisect
    import re

    source = "".join(lines).encode("utf-8")
    line_offsets = [0] + [match.end() for match in re.finditer(b"\n", source)]
    literal_prefix = re.compile(b"[rRuUbBfF]{0,2}(\"\"\"|'''|\"|')")

    def literal_end(match):
        quote = match.group(1)
        cursor = match.end()
        while cursor < len(source):
            if source.startswith(b"\\", cursor):
                cursor += 2
            elif source.startswith(quote, cursor):
                return cursor + len(quote)
            else:
                cursor += 1
        raise ValueError("Unable to recover string literal source range")

    for (line, column), nodes in missing:
        match = literal_prefix.match(source, line_offsets[line - 1] + column)
        if match is None:
            raise ValueError("Unable to locate string literal source range")
        while True:
            end = literal_end(match)
            cursor = end
            while cursor < len(source) and source[cursor] in b" \t\r\n\f":
                cursor += 1
            match = literal_prefix.match(source, cursor)
            if match is None:
                break
        end_line = bisect.bisect_right(line_offsets, end) - 1
        set_end(nodes, (end_line + 1, end - line_offsets[end_line]))


def _encode_tree(value):
    """Keep JSON nesting independent of AST depth using a flat reference table."""
    records = []
    indices = {}
    pending = []

    def encode(item):
        if isinstance(item, (ast.AST, list)):
            key = id(item)
            if key not in indices:
                indices[key] = len(records)
                records.append(None)
                pending.append(item)
            return {"ref": indices[key]}
        if isinstance(item, int) and not isinstance(item, bool):
            return {"int": hex(item)}
        if isinstance(item, bytes):
            return {"bytes": item.hex()}
        if isinstance(item, complex):
            return {"complex": [item.real, item.imag]}
        if item is Ellipsis:
            return {"ellipsis": True}
        return item

    root = encode(value)
    while pending:
        item = pending.pop()
        if isinstance(item, ast.AST):
            record = {
                "node": type(item).__name__,
                "base": "stmt" if isinstance(item, ast.stmt) else "expr" if isinstance(item, ast.expr) else "AST",
                "fields": {name: encode(field) for name, field in ast.iter_fields(item)},
                "attributes": {name: getattr(item, name) for name in item._attributes if hasattr(item, name)},
            }
        else:
            record = {"items": [encode(element) for element in item]}
        records[indices[id(item)]] = record
    return {"root": root, "nodes": records}


def _decode_tree(value):
    """Rebuild children before parents without recursive Python calls."""
    decoded = {}
    fallback_types = {}
    legacy_literal_fields = {"Str": "s", "Bytes": "s", "Num": "n", "NameConstant": "value"}

    def decode(item):
        if not isinstance(item, dict):
            return item
        if "ref" in item:
            return decoded[item["ref"]]
        if "int" in item:
            return int(item["int"], 16)
        if "bytes" in item:
            return bytes.fromhex(item["bytes"])
        if "complex" in item:
            return complex(*item["complex"])
        if "ellipsis" in item:
            return Ellipsis
        raise ValueError("Invalid syntax-validation value")

    root = value["root"]
    pending = [(root["ref"], False)] if isinstance(root, dict) and "ref" in root else []
    while pending:
        index, ready = pending.pop()
        if index in decoded:
            continue
        record = value["nodes"][index]
        if not ready:
            pending.append((index, True))
            children = record["items"] if "items" in record else record["fields"].values()
            pending.extend((child["ref"], False) for child in children if isinstance(child, dict) and "ref" in child)
            continue
        if "items" in record:
            decoded[index] = [decode(item) for item in record["items"]]
            continue

        fields = {name: decode(field) for name, field in record["fields"].items()}
        if record["node"] == "arguments":
            fields.setdefault("posonlyargs", [])
        node_name = record["node"]
        legacy_field = legacy_literal_fields.get(node_name)
        if legacy_field is not None:
            fields["value"] = fields.pop(legacy_field)
            node_name = "Constant"
        elif node_name == "Ellipsis":
            fields["value"] = Ellipsis
            node_name = "Constant"
        node_type = getattr(ast, node_name, None)
        if node_type is None:
            # New grammar nodes still expose all children to the policy walker.
            node_type = fallback_types.get(node_name)
            if node_type is None:
                node_type = type(node_name, (getattr(ast, record["base"]),), {"_fields": tuple(fields)})
                fallback_types[node_name] = node_type
        node = node_type(**fields)
        if type(node).__name__ == record["node"]:
            # Include newer fields on existing node types (e.g. type_params).
            node._fields = tuple(fields)
        for name, attribute in record["attributes"].items():
            setattr(node, name, attribute)
        decoded[index] = node
    return decode(root)


def parse_code(code: str, python_executable=None, future_flags=0) -> ast.Module:
    """Return a policy-walkable AST with the target interpreter's active future flags."""
    python_executable = sys.executable if python_executable is None else str(python_executable)
    result = subprocess.run(
        [
            python_executable,
            "-I",
            "-S",
            str(Path(__file__).resolve()),
            str(_VALIDATION_MEMORY_LIMIT_BYTES),
            str(future_flags),
        ],
        input=code,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    response = json.loads(result.stdout)
    if "error" in response:
        if response.get("error_type") == "RecursionError":
            raise RecursionError(response["error"])
        if response.get("error_type") == "MemoryError":
            raise MemoryError(response["error"])
        raise SyntaxError(response["error"])
    tree = _decode_tree(response["tree"])
    if not isinstance(tree, ast.Module):
        raise ValueError("Invalid syntax-validation response")
    return tree


def _write_validation_response():
    future_flags = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    tree = _parse_and_compile(sys.stdin.buffer.read().decode("utf-8"), future_flags)
    sys.stdout.write(json.dumps({"tree": _encode_tree(tree)}))


if __name__ == "__main__":
    _limit_validation_memory(int(sys.argv[1]) if len(sys.argv) > 1 else _VALIDATION_MEMORY_LIMIT_BYTES)
    try:
        _write_validation_response()
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        response = {"error": str(exc), "error_type": type(exc).__name__}
        print(json.dumps(response))
