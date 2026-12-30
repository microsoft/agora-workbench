"""Tests for code validation / filesystem screening in CodeExecutionServer."""

import __future__
import ast
import asyncio
import importlib
import json
import os
import shutil
import sys
import threading
import tracemalloc
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from .. import CodeExecutionServer, code_execution, syntax_validation
from ..auth import create_noop_auth_config
from ..code_execution_models import ServerConfig


@pytest.fixture(params=["host", "configured"])
def server(request, tmp_path):
    """Create a minimal CodeExecutionServer for validation tests (no env build)."""
    config = ServerConfig(
        name="test",
        type="uv",
        description="Test environment",
        dependency_file="# empty",
    )
    instance = CodeExecutionServer(server_config=config, auth_config=create_noop_auth_config())
    instance._kernel_wildcard_exports = {}
    for name in ("os", "posix", "nt", "glob", "pathlib", "re"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            instance._kernel_wildcard_exports[name] = set()
            continue
        instance._kernel_wildcard_exports[name] = set(
            getattr(module, "__all__", [name for name in vars(module) if not name.startswith("_")])
        )
    if request.param == "configured":
        python = tmp_path / "python"
        python.symlink_to(sys.executable)
        instance._python_executable = python
    return instance


# =====================================================================
# Basic / empty-code validation
# =====================================================================


class TestBasicValidation:
    def test_empty_code_rejected(self, server):
        ok, msg = server.validate_code("")
        assert ok is False
        assert "empty" in msg.lower()

    def test_whitespace_only_rejected(self, server):
        ok, msg = server.validate_code("   \n  \n  ")
        assert ok is False

    def test_simple_print_accepted(self, server):
        ok, msg = server.validate_code('print("hello")')
        assert ok is True
        assert msg is None

    @pytest.mark.parametrize("prior_cell", ["import re", "re = provider"])
    def test_prior_cell_regex_binding_does_not_establish_exemption(self, server, prior_cell):
        assert server.validate_code(prior_cell) == (True, None)
        ok, message = server.validate_code("re.compile('example')")
        assert ok is False
        assert "not allowed" in message.lower()

    def test_future_flags_do_not_skip_compilation(self):
        flags = __future__.barry_as_FLUFL.compiler_flag | ast.PyCF_ONLY_AST
        tree = syntax_validation.parse_code("assert 1 <> 2", future_flags=flags)
        assert isinstance(tree, ast.Module)
        with pytest.raises(SyntaxError, match="outside function"):
            syntax_validation.parse_code("return 1", future_flags=flags)

    def test_future_flags_preserve_target_version(self):
        python = shutil.which("python3.11")
        if python is None:
            pytest.skip("Python 3.11 is not installed")
        with pytest.raises(SyntaxError):
            syntax_validation.parse_code(
                "type Alias = int\nassert 1 <> 2", python, __future__.barry_as_FLUFL.compiler_flag
            )

    def test_large_hex_integer_accepted(self, server):
        code = "value = 0x" + "f" * 4096
        compile(code, "<test>", "exec")
        assert server.validate_code(code) == (True, None)

    def test_integer_transport_preserves_values_and_booleans(self):
        large = int("f" * 4096, 16)
        values = [True, False, 0, large, -large]
        tree = ast.Expression(body=ast.List(elts=[ast.Constant(value=value) for value in values], ctx=ast.Load()))
        payload = json.dumps(syntax_validation._encode_tree(tree))
        restored = syntax_validation._decode_tree(json.loads(payload))
        assert isinstance(restored, ast.Expression)
        actual = [node.value for node in ast.walk(restored) if isinstance(node, ast.Constant)]

        assert actual == values
        assert [type(value) for value in actual] == [type(value) for value in values]

    def test_unknown_node_kinds_reuse_decode_local_classes(self):
        future_type = type("FutureExpression", (ast.expr,), {"_fields": ("value",)})
        future_statement = type("FutureStatement", (ast.stmt,), {"_fields": ("value",)})
        tree = ast.Module(body=[], type_ignores=[])
        for value in range(64):
            tree.body.append(future_statement(value=future_type(value=ast.Constant(value=value))))
        payload = syntax_validation._encode_tree(tree)

        restored = syntax_validation._decode_tree(payload)
        assert isinstance(restored, ast.Module)
        nodes = [node for node in ast.walk(restored) if type(node).__name__ == "FutureExpression"]

        assert len(nodes) == 64
        assert len({type(node) for node in nodes}) == 1
        assert isinstance(nodes[0], ast.expr)
        assert len({type(node) for node in restored.body}) == 1
        assert isinstance(restored.body[0], ast.stmt)
        assert type(restored.body[0]) is not type(nodes[0])
        assert [node.value.value for node in nodes] == list(range(64))
        repeated = syntax_validation._decode_tree(payload)
        assert isinstance(repeated, ast.Module)
        other = next(node for node in ast.walk(repeated) if type(node).__name__ == "FutureExpression")
        assert type(other) is not type(nodes[0])

    def test_deep_valid_expression_accepted(self, server):
        code = "value = " + " - ".join(["1"] * 600)
        assert server.validate_code(code) == (True, None)

    def test_deep_expression_preserves_policy_screening(self, server):
        code = "value = " + " - ".join(["1"] * 599 + ["'/etc/data.csv'"])
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "outside the allowed" in msg

    def test_static_string_cache_retains_shared_fragments(self):
        parts = [f"{index:04d}" + "x" * 4092 for index in range(128)]
        code = "value = " + " + ".join(repr(part) for part in parts)
        expected = "".join(parts)
        expression = ast.parse(code).body[0].value
        cache = {}
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            resolved = code_execution._resolve_static_string(expression, cache)
            retained_bytes = tracemalloc.get_traced_memory()[0] - before
        finally:
            if not was_tracing:
                tracemalloc.stop()

        assert resolved == expected
        assert retained_bytes < 8 * len(code)

    def test_host_compilation_is_isolated(self, monkeypatch):
        def unexpected_compile(*args):
            pytest.fail("Submitted code must not be compiled in the server process")

        monkeypatch.setattr(syntax_validation, "_parse_and_compile", unexpected_compile)
        monkeypatch.setattr(syntax_validation, "_limit_validation_memory", unexpected_compile)
        assert isinstance(syntax_validation.parse_code("value = 1"), ast.Module)

    @pytest.mark.parametrize(
        "code",
        [
            "re.compile('example')\nimport re",
            "if enabled:\n    import re\nre.compile('example')",
            "def load_regex():\n    import re\nre.compile('example')",
        ],
    )
    def test_regex_exception_requires_preceding_unconditional_import(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code", ["import re\nre.compile('example')", "import re as regex\nregex.compile('example')"]
    )
    def test_imported_regex_compilation_requires_migration(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "agora_regex_compile" in message

    @pytest.mark.parametrize("code", ["agora_regex_compile('example')", "agora_regex_compile(b'example', flags=2)"])
    def test_trusted_regex_helper_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            '"λ docs"; from __future__ import annotations; π = "<blob>example</blob>"',
            (
                '"""module\ndocs"""\r\nfrom __future__ import (\r\n annotations,\r\n)\r\n'
                'path = ("<blob>" # comment\r\n "example</blob>")'
            ),
            "path = f\"{'<blob>example</blob>'}\"",
            "π = f\"λ {str('<blob>example</blob>')}\"",
            'path = f"""{(\n\'<blob>\'\n\'example</blob>\'\n)}"""',
            'path = f"""{f"{\'<blob>example</blob>\'}"}"""',
        ],
    )
    def test_legacy_source_ranges_preserved(self, monkeypatch, code):
        tree = ast.parse(code)
        expected = [
            (node, node.end_lineno, node.end_col_offset)
            for node in ast.walk(tree)
            if (isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)))
            or (node in tree.body and isinstance(node, (ast.Expr, ast.ImportFrom)))
        ]
        for node in ast.walk(tree):
            if isinstance(node, (ast.expr, ast.stmt)):
                del node.end_lineno
                del node.end_col_offset
                node._attributes = tuple(name for name in node._attributes if not name.startswith("end_"))
        monkeypatch.setattr(ast, "parse", lambda *_: tree)

        restored = syntax_validation._parse_and_compile(code)

        assert restored is tree
        for node, end_line, end_column in expected:
            assert (node.end_lineno, node.end_col_offset) == (end_line, end_column)
            assert "end_lineno" in node._attributes
            assert "end_col_offset" in node._attributes

    def test_compilation_memory_budget_rejects_input(self, server, monkeypatch):
        monkeypatch.setattr(syntax_validation, "_VALIDATION_MEMORY_LIMIT_BYTES", 32 * 1024 * 1024)
        assert server.validate_code("value = 1") == (True, None)

        code = "value = " + repr("x" * (8 * 1024 * 1024))
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "memory budget" in msg
        assert "Simplify" in msg
        assert "operator" not in msg
        assert server.validate_code("value = 2") == (True, None)

    @pytest.mark.parametrize("operands", [1200, 3000])
    def test_interpreter_depth_limit_reported_as_input_error(self, server, operands):
        code = "value = " + " - ".join(["1"] * operands)
        try:
            syntax_validation._parse_and_compile(code)
        except RecursionError:
            pass
        else:
            pytest.skip("This interpreter accepts the probed expression depth")

        ok, msg = server.validate_code(code)
        assert ok is False
        assert "too deeply nested" in msg
        assert "Simplify" in msg
        assert "operator" not in msg

    def test_syntax_error_rejected(self, server):
        ok, msg = server.validate_code("print('unclosed string")
        assert ok is False
        assert "SyntaxError" in msg
        assert "line 1" in msg

    @pytest.mark.parametrize(
        "code",
        [
            "return 1",
            "break",
            "continue",
            "nonlocal missing",
            "def duplicate(value, value):\n    pass",
            "value = 1\nfrom __future__ import annotations",
        ],
    )
    def test_compilation_errors_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "SyntaxError" in msg
        assert "line " in msg

    @pytest.mark.parametrize(
        "code",
        [
            "snippet = '''!echo example\n%%bash\n%system echo example'''\nprint(snippet)",
            "value = 5 % 2  # !echo example; %%bash; %system\nprint(value)",
            "import asyncio\nawait asyncio.sleep(0)",
            "assert False, 'validation must not execute submitted code'",
            "async for value in stream:\n    pass",
            "async with manager:\n    pass",
            "values = [b'\\xff', 2j, ..., 1e309]",
            "label = 'λ é 日本語'",
        ],
    )
    def test_valid_python_remains_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            pytest.param("!echo example", id="shell-escape"),
            pytest.param("%%bash\necho example", id="cell-magic"),
            pytest.param("%system echo example", id="line-magic"),
            pytest.param("output = !echo example", id="shell-capture"),
            pytest.param("value = 1\n!echo example", id="mixed-python"),
            pytest.param("return 1", id="return-outside-function"),
            pytest.param("break", id="break-outside-loop"),
        ],
    )
    @pytest.mark.parametrize(
        "executor,kernel_executor,kwargs",
        [
            pytest.param("_execute_code", "execute_code_for_session", {}, id="foreground"),
            pytest.param("_execute_code_background", "start_background_execution_for_session", {}, id="background"),
            pytest.param(
                "_execute_code_with_promotion",
                "start_promoted_execution_for_session",
                {"promotion_threshold_s": 1.0},
                id="promotion",
            ),
        ],
    )
    async def test_notebook_syntax_rejected_before_kernel(
        self, server, monkeypatch, code, executor, kernel_executor, kwargs
    ):
        execute = AsyncMock()
        monkeypatch.setattr(server.session_manager, kernel_executor, execute)

        if executor == "_execute_code_background":
            with pytest.raises(ValueError, match="valid Python"):
                await server._execute_code_background(code, timeout=10)
        else:
            result = await getattr(server, executor)(code, timeout=10, **kwargs)
            assert result.success is False
            assert "valid Python" in result.error

        execute.assert_not_awaited()

    @pytest.mark.parametrize(
        "executor,kernel_executor,kwargs",
        [
            pytest.param("_execute_code", "execute_code_for_session", {}, id="foreground"),
            pytest.param("_execute_code_background", "start_background_execution_for_session", {}, id="background"),
            pytest.param(
                "_execute_code_with_promotion",
                "start_promoted_execution_for_session",
                {"promotion_threshold_s": 1.0},
                id="promotion",
            ),
        ],
    )
    async def test_validation_does_not_block_event_loop(self, server, monkeypatch, executor, kernel_executor, kwargs):
        started = threading.Event()
        release = threading.Event()
        request_context = ContextVar("validation_request_context")
        request_context.set("request")
        execute = AsyncMock()
        monkeypatch.setattr(server.session_manager, kernel_executor, execute)

        def validate(code):
            assert request_context.get() == "request"
            started.set()
            release.wait(timeout=5)
            return False, "validation rejected"

        monkeypatch.setattr(server, "validate_code", validate)

        async def submit():
            if executor == "_execute_code_background":
                with pytest.raises(ValueError, match="validation rejected"):
                    await server._execute_code_background("pass", timeout=10)
            else:
                result = await getattr(server, executor)("pass", timeout=10, **kwargs)
                assert result.success is False
                assert result.error == "validation rejected"

        task = asyncio.create_task(submit())
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=6)
            assert not task.done(), "The event loop was blocked until validation returned"
            execute.assert_not_awaited()
        finally:
            release.set()
            await task
        execute.assert_not_awaited()


class TestExecutionInterpreterGrammar:
    @pytest.fixture
    def python312(self):
        python = shutil.which("python3.12")
        if python is None:
            pytest.skip("Python 3.12 is not installed")
        return Path(python)

    @pytest.mark.parametrize(
        "code",
        [
            "type Alias = int",
            "def identity[T](value: T) -> T:\n    return value",
            'value = f"{dict(key="value")}"',
        ],
    )
    def test_python312_syntax_accepted(self, server, python312, code):
        server._python_executable = python312
        assert server.validate_code(code) == (True, None)

    def test_python312_large_integer_accepted(self, server, python312):
        server._python_executable = python312
        code = "type Alias = int\nvalue = 0x" + "f" * 4096
        assert server.validate_code(code) == (True, None)

    def test_python312_deep_addition_accepted(self, server, python312):
        server._python_executable = python312
        code = "value = " + " + ".join(["1"] * 2000)
        assert server.validate_code(code) == (True, None)

    def test_python312_deep_concatenation_preserves_policy(self, server, python312):
        server._python_executable = python312
        code = "path = " + " + ".join(["''"] * 2000 + ["'.'", "'.'"])
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "traversal" in msg

    @pytest.mark.parametrize(
        "code,expected",
        [
            ("import subprocess", "not allowed"),
            ("import os as operating\nlisting = operating.listdir\nlisting('.')", "not allowed"),
            ("path = '/etc/data.csv'", "outside the allowed"),
            ("type Restricted = '/etc/data.csv'", "outside the allowed"),
            ("def annotated[T: '/etc/data.csv']():\n    pass", "outside the allowed"),
            ("!echo example", "SyntaxError"),
            ("return 1", "SyntaxError"),
        ],
    )
    def test_policy_applied_to_python312_syntax(self, server, python312, code, expected):
        server._python_executable = python312
        ok, msg = server.validate_code(f"type Alias = int\n{code}")
        assert ok is False
        assert expected in msg

    def test_configured_policy_preserved(self, server, python312):
        server._python_executable = python312
        server._BLOCKED_MODULES = {"math"}
        ok, msg = server.validate_code("type Alias = int\nimport math")
        assert ok is False
        assert "not allowed" in msg
        server._ALLOWED_PATH_PREFIXES = ("/custom",)
        assert server.validate_code("type Alias = int\npath = '/custom/data.csv'") == (True, None)

    def test_older_interpreter_rejects_new_syntax(self, server):
        python = shutil.which("python3.11")
        if python is None:
            pytest.skip("Python 3.11 is not installed")
        server._python_executable = Path(python)
        ok, msg = server.validate_code("type Alias = int")
        assert ok is False
        assert "SyntaxError" in msg

    def test_unavailable_interpreter_does_not_fall_back(self, server, tmp_path):
        server._python_executable = tmp_path / "missing-python"
        ok, msg = server.validate_code("print('hello')")
        assert ok is False
        assert "execution interpreter" in msg

    def test_interpreter_timeout_rejected(self, server, monkeypatch, tmp_path):
        server._python_executable = tmp_path / "python"

        def timed_out(*args, **kwargs):
            raise syntax_validation.subprocess.TimeoutExpired(cmd="python", timeout=10)

        monkeypatch.setattr(syntax_validation.subprocess, "run", timed_out)
        ok, msg = server.validate_code("print('hello')")
        assert ok is False
        assert "execution interpreter" in msg

    @pytest.mark.parametrize(
        "node_name,field,value",
        [
            ("Str", "s", "λ é 日本語"),
            ("Bytes", "s", b"\x00\xff"),
            ("Num", "n", 42),
            ("Num", "n", 1.25),
            ("Num", "n", 2j),
            ("NameConstant", "value", True),
            ("NameConstant", "value", False),
            ("NameConstant", "value", None),
            ("Ellipsis", None, Ellipsis),
        ],
    )
    def test_legacy_literals_normalized_without_aliases(self, monkeypatch, node_name, field, value):
        fields = {} if field is None else {field: value}
        legacy_type = type(node_name, (ast.expr,), {"_fields": tuple(fields)})
        legacy = legacy_type(**fields, lineno=2, col_offset=4)
        payload = json.loads(json.dumps(syntax_validation._encode_tree(legacy)))
        monkeypatch.delattr(ast, node_name, raising=False)

        restored = syntax_validation._decode_tree(payload)

        assert isinstance(restored, ast.Constant)
        assert restored.value == value
        assert type(restored.value) is type(value)
        assert restored.lineno == 2
        assert restored.col_offset == 4

    @pytest.mark.parametrize(
        "code,expected",
        [
            ("open('/etc/data.csv')", "outside the allowed"),
            ("path = f'/etc/{name}'", "outside the allowed"),
            ("path = '.' + '.'", "traversal"),
            ("display = f'{done}/{total}'", None),
        ],
    )
    def test_legacy_strings_preserve_policy_without_aliases(self, server, monkeypatch, code, expected):
        payload = syntax_validation._encode_tree(ast.parse(code))
        for record in payload["nodes"]:
            if record.get("node") == "Constant":
                record["node"] = "Str"
                record["fields"] = {"s": record["fields"]["value"]}
        monkeypatch.delattr(ast, "Str", raising=False)
        restored = syntax_validation._decode_tree(payload)
        monkeypatch.setattr(code_execution, "parse_code", lambda *_: restored)

        ok, msg = server.validate_code(code)

        if expected is None:
            assert (ok, msg) == (True, None)
        else:
            assert ok is False
            assert expected in msg

    def test_legacy_argument_nodes_preserve_policy(self, server, monkeypatch):
        code = "def helper(value='/etc/data.csv'):\n    return value"
        tree = ast.parse(code)
        for node in ast.walk(tree):
            if isinstance(node, ast.arguments):
                del node.posonlyargs
        restored = syntax_validation._decode_tree(syntax_validation._encode_tree(tree))
        monkeypatch.setattr(code_execution, "parse_code", lambda *_: restored)

        ok, msg = server.validate_code(code)
        assert ok is False
        assert "outside the allowed" in msg


# =====================================================================
# Public execution integration
# =====================================================================


class TestPublicExecutionValidation:
    @pytest.fixture
    async def public_execution(self, server, monkeypatch):
        session_id = server.session_manager.create_session(
            data={}, user_identity="test", user_token="test", token_claims={}
        )
        session = server.session_manager.get_session(session_id)
        kernel = AsyncMock(return_value=("ok", "", True, [], []))
        monkeypatch.setattr(server, "_get_or_create_session", AsyncMock(return_value=session))
        monkeypatch.setattr(server, "_inject_tool_proxies", AsyncMock(return_value=None))
        monkeypatch.setattr(server.session_manager, "execute_code_for_session", kernel)
        monkeypatch.setattr(
            session.data_manager, "get_cache_path", AsyncMock(return_value=Path("/tmp/cache/example.csv"))
        )
        try:
            yield code_execution.build_tool(server), session, kernel
        finally:
            await server.session_manager.aclose_session(session_id)

    async def test_no_host_parser(self, public_execution, monkeypatch):
        execute, _, kernel = public_execution
        code = "value = 1"
        original_parse = ast.parse

        def unexpected_parse(source, *args, **kwargs):
            if source == code:
                raise AssertionError("Submitted code must not be parsed in the server process")
            return original_parse(source, *args, **kwargs)

        with monkeypatch.context() as host_parser:
            host_parser.setattr(ast, "parse", unexpected_parse)
            payload = json.loads(await execute(None, code))

        assert payload["success"] is True
        kernel.assert_awaited_once()

    async def test_configured_grammar_resolves_assets(self, server, public_execution):
        python = shutil.which("python3.12")
        if python is None:
            pytest.skip("Python 3.12 is not installed")
        server._python_executable = Path(python)
        execute, session, kernel = public_execution

        payload = json.loads(await execute(None, "type Alias = int\npath = '<blob>example</blob>'"))

        assert payload["success"] is True
        session.data_manager.get_cache_path.assert_awaited_once_with("<blob>example</blob>")
        assert "<blob>example</blob>" not in kernel.await_args.kwargs["code"]

    async def test_session_future_grammar_resolves_assets(self, server, public_execution, monkeypatch):
        flags = __future__.barry_as_FLUFL.compiler_flag
        monkeypatch.setattr(server.session_manager, "get_compiler_flags_for_session", AsyncMock(return_value=flags))
        execute, session, kernel = public_execution

        payload = json.loads(await execute(None, "assert 1 <> 2\npath = '<blob>example</blob>'"))

        assert payload["success"] is True, payload.get("error")
        session.data_manager.get_cache_path.assert_awaited_once_with("<blob>example</blob>")
        assert "<blob>example</blob>" not in kernel.await_args.kwargs["code"]
        assert "1 <> 2" in kernel.await_args.kwargs["code"]
        ok, error = server.validate_code("assert 1 <> 2")
        assert ok is False
        assert "SyntaxError" in error

    @pytest.mark.parametrize(
        "code",
        [
            "path = f\"{'<blob>example</blob>'}\"",
            "π = f\"λ {str('<blob>example</blob>')}\"",
            'path = f"""{(\n\'<blob>\'\n\'example</blob>\'\n)}"""',
        ],
    )
    @pytest.mark.parametrize("python_version", ["python3.6", "python3.7"])
    async def test_legacy_fstring_assets(self, server, public_execution, code, python_version):
        python = shutil.which(python_version)
        if python is None:
            pytest.skip(f"{python_version} is not installed")
        server._python_executable = Path(python)
        execute, session, kernel = public_execution

        payload = json.loads(await execute(None, code))

        assert payload["success"] is True, payload.get("error")
        session.data_manager.get_cache_path.assert_awaited_once_with("<blob>example</blob>")
        assert "<blob>" not in kernel.await_args.kwargs["code"]

    @pytest.mark.parametrize("execution_mode", ["sync", "async_only", "adaptive"])
    async def test_invalid_future_import_does_not_resolve_assets(self, server, public_execution, execution_mode):
        server.server_config.execution_mode = execution_mode
        execute, session, kernel = public_execution

        payload = json.loads(await execute(None, "path = '<blob>example</blob>'\nfrom __future__ import annotations"))

        assert payload["success"] is False
        assert "SyntaxError" in payload["error"]
        assert "line 2" in payload["error"]
        session.data_manager.get_cache_path.assert_not_awaited()
        kernel.assert_not_awaited()

    async def test_public_compilation_memory_budget(self, public_execution, monkeypatch):
        execute, _, kernel = public_execution
        monkeypatch.setattr(syntax_validation, "_VALIDATION_MEMORY_LIMIT_BYTES", 32 * 1024 * 1024)

        payload = json.loads(await execute(None, "value = " + repr("x" * (8 * 1024 * 1024))))

        assert payload["success"] is False
        assert "memory budget" in payload["error"]
        assert "operator" not in payload["error"]
        kernel.assert_not_awaited()

    @pytest.mark.parametrize(
        "prologue",
        [
            "from __future__ import annotations\n",
            '"""module docs"""\nfrom __future__ import (annotations,)\nfrom __future__ import division\n',
            '"module docs"; from __future__ import annotations; ',
            '"λ\u2028docs"; from __future__ import annotations; ',
        ],
    )
    async def test_asset_preamble_preserves_future_imports(self, public_execution, prologue):
        execute, _, kernel = public_execution

        payload = json.loads(await execute(None, prologue + "path = '<blob>example</blob>'"))

        assert payload["success"] is True
        kernel.assert_awaited_once()

    async def test_configured_deep_expression(self, server, public_execution):
        python = shutil.which("python3.12")
        if python is None:
            pytest.skip("Python 3.12 is not installed")
        server._python_executable = Path(python)
        execute, _, kernel = public_execution

        payload = json.loads(await execute(None, "value = " + " + ".join(["1"] * 3000)))

        assert payload["success"] is True
        kernel.assert_awaited_once()

    async def test_extraction_does_not_block_event_loop(self, public_execution, monkeypatch):
        execute, _, kernel = public_execution
        started = threading.Event()
        release = threading.Event()
        request_context = ContextVar("extraction_request_context")
        request_context.set("request")

        def extract(*args, **kwargs):
            assert request_context.get() == "request"
            started.set()
            release.wait(timeout=5)
            raise ValueError("extraction rejected")

        monkeypatch.setattr(code_execution, "extract_references", extract)
        task = asyncio.create_task(execute(None, "value = 1"))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=6)
            assert not task.done(), "Asset extraction blocked the server event loop"
            kernel.assert_not_awaited()
        finally:
            release.set()
            await task


# =====================================================================
# Blocked modules
# =====================================================================


class TestBlockedModules:
    @pytest.mark.parametrize(
        "code",
        [
            "import subprocess",
            "import shutil",
            "from subprocess import run",
            "from shutil import copytree",
            "from http.server import SimpleHTTPRequestHandler",
            "import subprocess as sp",
            "import importlib",
            "import importlib.util as loader",
            "from importlib import import_module as load",
            "from importlib.machinery import SourceFileLoader",
            "import ctypes as native",
            "from ctypes import CDLL as loader",
            "import ctypes.util",
            "import _ctypes",
            "import _imp",
            "import _frozen_importlib",
            "from _frozen_importlib_external import SourceFileLoader",
        ],
    )
    def test_blocked_module_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import numpy as np",
            "import pandas as pd",
            "from pathlib import Path",
            "import os",  # os itself is allowed; only certain calls are blocked
            "import json",
        ],
    )
    def test_allowed_module_accepted(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is True


# =====================================================================
# Compound call targets
# =====================================================================


class TestReceiverAndRegexPolicy:
    @pytest.mark.parametrize(
        "code",
        [
            "import os\nimport os\nos.sep.replace('a', 'b')",
            "from os import sep\nfrom os import sep\nsep.replace('a', 'b')",
            "from pathlib import Path\nfrom pathlib import Path\nPath('report.csv').stem.replace('a', 'b')",
        ],
    )
    def test_identical_repeated_imports_preserve_proofs(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nos = unknown\nimport os\nos.sep.replace('a', 'b')",
            "import os\nimport other as os\nimport os\nos.sep.replace('a', 'b')",
            "import os\nimport os\nfrom unknown import *\nos.sep.replace('a', 'b')",
        ],
    )
    def test_repeated_imports_with_conflicting_bindings_remain_screened(self, server, code):
        assert server.validate_code(code)[0] is False

    @pytest.mark.parametrize("kind", ["list", "generator", "set", "dict"])
    def test_attribute_comprehension_targets_are_screened(self, server, kind):
        expression = {
            "list": "[item for module.changed in values]",
            "generator": "(item for module.changed in values)",
            "set": "{item for module.changed in values}",
            "dict": "{item: item for module.changed in values}",
        }[kind]
        code = f"import workflow as module\n{expression}\nmodule.rename('a', 'b')"
        assert server.validate_code(code)[0] is False

    @pytest.mark.timeout(5)
    def test_cyclic_receiver_proofs_are_discarded(self):
        tree = ast.parse("value = value.strip()\nvalue.replace('a', 'b')")
        tree.body[0].end_lineno = None
        tree.body[0].end_col_offset = None
        proofs = code_execution._safe_receiver_types(tree, {})
        assert all(node not in proofs for node in ast.walk(tree) if isinstance(node, ast.Name))

    def test_regex_helper_call_wrapper_is_not_a_supported_target(self, server):
        assert server.validate_code("(agora_regex_compile if enabled else print).__call__('abc')")[0] is False

    def test_export_probe_keeps_loader_path_without_python_startup_overrides(self, monkeypatch):
        monkeypatch.setenv("LD_LIBRARY_PATH", "/runtime/lib")
        monkeypatch.setenv("PYTHONPATH", "/untrusted/python")
        run = MagicMock(return_value=SimpleNamespace(returncode=0, stdout='{"os": []}'))
        monkeypatch.setattr(code_execution.subprocess, "run", run)
        code_execution._read_kernel_wildcard_exports.cache_clear()
        try:
            assert code_execution._read_kernel_wildcard_exports("/runtime/python") == {"os": set()}
            env = run.call_args.kwargs["env"]
            assert env["LD_LIBRARY_PATH"] == "/runtime/lib"
            assert "PYTHONPATH" not in env
        finally:
            code_execution._read_kernel_wildcard_exports.cache_clear()

    @pytest.mark.parametrize(
        "code",
        [
            "import workflow as first, workflow as second\nfirst.rename = override\nsecond.rename('a', 'b')",
            "import workflow as first, workflow as second\ndel first.rename\nsecond.rename('a', 'b')",
            "import workflow as first, workflow as second\nfirst.rename += override\nsecond.rename('a', 'b')",
            "import workflow as first\nsecond = first\nthird = second\nsecond.rename = override\nfirst.rename('a', 'b')",
            "import pathlib as first, pathlib as second\nfirst.Path = unknown\nsecond.Path('tmp').glob('*')",
            "import pathlib as module\nfrom pathlib import Path\nalias = Path\nalias.glob = unknown\nmodule.Path('tmp').glob('*')",
            "from pathlib import Path\nfirst = Path('tmp')\nsecond = first\nfirst.glob = unknown\nsecond.glob('*')",
            "import workflow as first, other_workflow as second\nchosen = first if enabled else second\nfirst.rename = override\nchosen.rename('a', 'b')",
            "import workflow as module\nfactory().rename = override\nmodule.rename('a', 'b')",
            "import workflow as module\nmodule.tools.rename = override\nmodule.rename('a', 'b')",
            "import workflow as first\nalias = first\ndef mutate():\n    alias.rename = override\nmutate()\nfirst.rename('a', 'b')",
            "import workflow as first, workflow as second\ndef run():\n    return second.rename('a', 'b')\nfirst.rename = override",
            "import workflow as first, workflow as second\nfor item in items:\n    second.rename('a', 'b')\n    first.rename = override",
            "import os as first\nalias = first\nalias.sep = unknown\nfrom os import sep\nsep.replace('a', 'b')",
        ],
    )
    def test_attribute_mutations_invalidate_shared_or_uncertain_receivers(self, server, code):
        assert server.validate_code(code)[0] is False

    @pytest.mark.parametrize(
        "code",
        [
            "import workflow as first, workflow as second\nsecond.rename('a', 'b')\nfirst.rename = override",
            "import workflow as first, other_workflow as second\nfirst.rename = override\nsecond.rename('a', 'b')",
            "import workflow as shared\ndef mutate():\n    import other_workflow as shared\n    shared.rename = override\nshared.rename('a', 'b')",
            "factory().changed = unknown\ntext = 'abc'\ncopied = text\ncopied.replace('a', 'b')",
            "text = 'abc'\nfactory().changed = unknown\ntext = 'def'\ncopied = text\ncopied.replace('d', 'e')",
            "text = 'abc'\ncopied = text\nimport workflow as module\nmodule.rename = override\ncopied.replace('a', 'b')",
            "from os import sep\nimport os as module\nmodule.sep = unknown\nsep.replace('a', 'b')",
            "import pathlib as module\nConstructor = module.Path\nmodule.Path = unknown\nConstructor('tmp').glob('*')",
        ],
    )
    def test_attribute_mutations_preserve_distinct_or_preceding_proofs(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from .pathlib import Path\nPath('tmp').glob('*')",
            "from .os import sep\nsep.replace('a', 'b')",
            "from .pathlib import *\nPath('tmp').glob('*')",
            "def walk(value):\n    return value\nfrom .pathlib import *\nwalk(1)",
        ],
    )
    def test_relative_imports_do_not_prove_stdlib_receivers(self, server, code):
        assert server.validate_code(code)[0] is False

    def test_relative_member_alias_has_unknown_not_stdlib_provenance(self, server):
        assert server.validate_code("from .os import listdir as custom\ncustom('data')") == (True, None)

    @pytest.mark.parametrize(
        "assignment",
        [
            "left, right = ('abc', 'def')",
            "[left, right] = ['abc', 'def']",
            "left, [right, third] = ('abc', ['def', 'ghi'])",
        ],
    )
    def test_fixed_literal_unpacking_proves_each_receiver(self, server, assignment):
        assert server.validate_code(assignment + "\nleft.replace('a', 'b')\nright.replace('d', 'e')") == (True, None)

    @pytest.mark.parametrize(
        "assignment",
        [
            "left, right = factory()",
            "left, right = ('abc', unknown)",
            "left, right = (*items, 'def')",
        ],
    )
    def test_unresolved_unpacking_remains_screened(self, server, assignment):
        assert server.validate_code(assignment + "\nright.replace('d', 'e')")[0] is False

    @pytest.mark.parametrize("with_mutations", [False, True])
    def test_loaded_name_context_work_is_linear(self, with_mutations):
        def work(length):
            source = " + ".join("value" + str(index) for index in range(length))
            if with_mutations:
                source = (
                    "import workflow as shared\n"
                    + "".join(f"value{index} = shared\n" for index in range(length))
                    + "shared.changed = unknown\n" * length
                    + source
                )
            tree = ast.parse(source)
            count = 0
            previous = sys.gettrace()

            def trace(frame, event, arg):
                nonlocal count
                if event == "line" and frame.f_code.co_filename == code_execution.__file__:
                    count += 1
                return trace

            try:
                sys.settrace(trace)
                code_execution._safe_receiver_types(tree, {})
            finally:
                sys.settrace(previous)
            return count

        assert work(160) <= 2.6 * work(80)

    @pytest.mark.parametrize("receiver", ["os if enabled else Path('tmp')", "Path('tmp') if enabled else os"])
    @pytest.mark.parametrize("member", ["replace", "remove", "iterdir", "rglob"])
    def test_mixed_family_method_alias_matches_direct_call(self, server, receiver, member):
        setup = "import os\nfrom pathlib import Path\n"
        direct = server.validate_code(f"{setup}({receiver}).{member}('example')")[0]
        alias = server.validate_code(f"{setup}f = ({receiver}).{member}\nf('example')")[0]
        assert direct is False
        assert alias is direct

    @pytest.mark.parametrize(
        "code",
        [
            "import workflow as os\ndef unrelated(os=None):\n    pass\nos.replace('a', 'b')",
            "import workflow as os\ndef unrelated():\n    os = unknown\nx = os\nx.replace('a', 'b')",
            "text = 'abc'\ndef unrelated():\n    text = unknown\ntext.replace('a', 'b')",
            "def run(text):\n    text = 'abc'\n    return text.replace('a', 'b')",
            "def run():\n    text = 'abc'\n    def nested():\n        return text.replace('a', 'b')\n    return nested()",
            "from math import *\ntext = 'abc'\ntext.replace('a', 'b')",
            "text = unknown\ntext = 'abc'\ntext.replace('a', 'b')",
            "import workflow as os\ndef run():\n    global os\n    return os.replace('a', 'b')",
            "global text\ntext = 'abc'\ntext.replace('a', 'b')",
            "def run():\n    text = 'abc'\n    def nested():\n        nonlocal text\n        return text.replace('a', 'b')",
            "Path = unknown\nfrom math import *\nfrom pathlib import Path\nPath('report.csv').stem.replace('a', 'b')",
        ],
    )
    def test_lexical_and_preceding_receiver_bindings(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "text = 'abc'\ndef run(text):\n    return text.replace('a', 'b')",
            "text = 'abc'\ndef run():\n    return text.replace('a', 'b')\n    text = unknown",
            "text = 'abc'\nfrom math import *\ntext.replace('a', 'b')",
            "text = 'abc'\ndef run():\n    return text.replace('a', 'b')\ntext = unknown",
            "text = 'abc'\nfor item in items:\n    text.replace('a', 'b')\n    text = unknown",
            "text = 'abc'\nif enabled:\n    text = unknown\ntext.replace('a', 'b')",
            "text = 'abc'\nfor item in items:\n    text.replace('a', 'b')\n    from math import *",
            "text = 'abc'\ndef run():\n    global text\n    text = unknown\nrun()\ntext.replace('a', 'b')",
        ],
    )
    def test_unproven_lexical_or_repeated_bindings_remain_screened(self, server, code):
        assert server.validate_code(code)[0] is False

    @pytest.mark.parametrize("member", ["name", "stem", "suffix", "drive", "root", "anchor"])
    def test_proven_path_string_properties(self, server, member):
        assert server.validate_code(
            f"from pathlib import Path\nPath('report.csv').{member}.replace('report', 'summary')"
        ) == (True, None)
        assert server.validate_code(f"factory().{member}.replace('report', 'summary')")[0] is False

    def test_configured_kernel_wildcard_exports_not_server_exports(self, server):
        code = "def posix_spawn(value):\n    return value\nfrom os import *\nposix_spawn(1)"
        server._kernel_wildcard_exports = {"os": {"popen"}}
        assert server.validate_code(code) == (True, None)
        server._kernel_wildcard_exports = {"os": {"popen", "posix_spawn"}}
        assert server.validate_code(code)[0] is False
        server._kernel_wildcard_exports = {}
        assert server.validate_code(code)[0] is False

    def test_configured_interpreter_export_probe(self):
        exports = code_execution._read_kernel_wildcard_exports(sys.executable)
        assert exports is not None
        assert set(exports["os"]) == set(os.__all__)

    def test_validation_uses_prepared_exports_without_reprobing(self, server, monkeypatch):
        server._python_executable = Path(sys.executable)
        server._kernel_wildcard_exports = {"os": {"popen"}}
        probe = MagicMock(side_effect=AssertionError("validation must not probe wildcard exports"))
        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", probe)
        code = "def posix_spawn(value):\n    return value\nfrom os import *\nposix_spawn(1)"
        assert server.validate_code(code) == (True, None)
        probe.assert_not_called()
        del server._kernel_wildcard_exports
        assert server.validate_code(code)[0] is False
        assert server.validate_code("print('ready')") == (True, None)
        probe.assert_not_called()

    @pytest.mark.parametrize("selector", ["{}", "{} if enabled else print", "{} or print", "chosen := {}"])
    @pytest.mark.parametrize(
        "target",
        [
            "workflow.fork",
            "factory().replace",
            "p.iterdir",
            "data.joinpath('child').iterdir",
            "data.from_uri('file:///tmp/x').iterdir",
        ],
    )
    def test_unknown_receivers_have_direct_compound_parity(self, server, selector, target):
        assert server.validate_code(f"({selector.format(target)})('example')")[0] is False

    @pytest.mark.parametrize(
        "code",
        [
            "('a' if enabled else 'b').replace('a', 'b')",
            "text = 'abc'\ntext.strip().replace('a', 'b')",
            "['a'].copy().remove('a')",
            "import workflow\nworkflow.fork()",
            "import os\nos.linesep.strip().replace('a', 'b')",
            "import os\nos.linesep.replace('a', 'b')",
            "import os as source\nsource.sep.replace('a', 'b')",
            "import os\nsource = os\nsource.linesep.replace('a', 'b')",
            "from pathlib import Path\np = Path('tmp')\np.glob('*')",
            "f = 'abc'.replace\nf('a', 'b')",
        ],
    )
    def test_explicit_safe_results_remain_supported(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "text = 'abc'\ntext = unknown\ntext.replace('a', 'b')",
            "text.replace('a', 'b')\ntext = 'abc'",
            "text = 'abc'\ndef run(text):\n    return text.replace('a', 'b')",
            "('a' if enabled else unknown).replace('a', 'b')",
            "import workflow\nworkflow = unknown\nworkflow.fork()",
            "from pathlib import Path\n(Path('tmp') if enabled else unknown).glob('*')",
            "from pathlib import Path\nf = (Path('tmp') if enabled else unknown).glob\nf('*')",
            "f = factory().replace\nf('a', 'b')",
            "replace = 'abc'.replace\nreplace('a', 'b')",
        ],
    )
    def test_partial_or_conflicting_proofs_do_not_exempt_receivers(self, server, code):
        assert server.validate_code(code)[0] is False

    @pytest.mark.parametrize(
        "code",
        [
            "import re\n(re.compile if enabled else print)('example')",
            "import re\nrx = re.compile\nrx('example')",
            "from re import compile as rx\nrx('example')",
            "agora_regex_compile = replacement",
            "def run(agora_regex_compile):\n    pass",
            "saved = agora_regex_compile",
            "list(map(agora_regex_compile, patterns))",
        ],
    )
    def test_legacy_compilation_and_reserved_rebinding_rejected(self, server, code):
        assert server.validate_code(code)[0] is False


class TestCompoundCallTargets:
    @pytest.mark.parametrize("selector", ["{} if enabled else helper", "{} or helper", "chosen := {}"])
    @pytest.mark.parametrize(
        "target, policy, blocked_name",
        [
            ("eval", None, None),
            ("compile", None, None),
            ("popen", None, None),
            ("walk", None, None),
            ("open", "_BLOCKED_FS_CALLS", "open"),
            ("provider.open", "_BLOCKED_FS_CALLS", "open"),
            ("'abc'.replace", "_BLOCKED_DANGEROUS_CALLS", "replace"),
        ],
    )
    def test_prohibitions_match_direct_calls(self, server, selector, target, policy, blocked_name):
        if policy:
            setattr(server, policy, getattr(server, policy) | {blocked_name})
        assert server.validate_code(f"{target}('example')")[0] is False
        ok, message = server.validate_code(f"({selector.format(target)})('example')")
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize("selector", ["{} if enabled else print", "{} or print", "chosen := {}"])
    @pytest.mark.parametrize(
        "setup, target",
        [
            ("from os import *\ndef popen(value):\n    return value", "popen"),
            (
                "import os\ndef walk(value):\n    return value\ndef unrelated():\n    walk = os.walk",
                "walk",
            ),
        ],
    )
    def test_proven_helpers_match_direct_calls(self, server, selector, setup, target):
        assert server.validate_code(f"{setup}\n{target}(1)") == (True, None)
        assert server.validate_code(f"{setup}\n({selector.format(target)})(1)") == (True, None)

    @pytest.mark.parametrize("assigned_lambda", [False, True])
    def test_recursive_helpers_keep_their_scope_proof(self, server, assigned_lambda):
        value = "0 if not value else (popen if enabled else print)(value - 1)"
        definition = f"popen = lambda value: {value}" if assigned_lambda else f"def popen(value):\n    return {value}"
        assert server.validate_code(f"from os import *\n{definition}\npopen(2)") == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "(popen if enabled else print)(1)\ndef popen(value):\n    return value",
            "def popen(value):\n    return value\ndef run(popen):\n    return (popen if enabled else print)(1)",
            "def popen(value):\n    return value\n(popen if enabled else walk)(1)",
            "from os import *\ndef popen(value):\n    return value\n(popen if enabled else os.popen)(1)",
            "from pathlib import Path\nwalk = Path('tmp').glob\n(walk if enabled else print)('*')",
        ],
    )
    def test_every_callable_requires_its_own_scope_proof(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "def walk(value):\n    return value\n(walk if enabled else helper)(1)",
            "('abc'.replace if enabled else helper)('a', 'b')",
            "(helper if eval else other)(1)",
            "((lambda: eval) if enabled else helper)()",
            "(factory(eval) if enabled else helper)()",
            "(agora_regex_compile if enabled else helper)('example')",
            "(chosen := agora_regex_compile)('example')",
        ],
    )
    def test_supported_compound_targets_remain_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize("blocked", [False, True])
    def test_compound_target_analysis_is_bounded(self, server, monkeypatch, blocked):
        length = 128
        names = [f"helper{i}" for i in range(length)] + (["eval"] if blocked else [])
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def counted_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", counted_resolve)
        ok, message = server.validate_code("(" + " or ".join(names) + ")('example')")
        assert ok is not blocked, message
        assert resolutions <= 4 * (length + 1)


# =====================================================================
# Blocked OS process calls
# =====================================================================


class TestBlockedOSProcessCalls:
    @pytest.mark.parametrize(
        "call",
        [
            "popen('echo example')",
            "execl('echo', 'echo', 'example')",
            "execle('echo', 'echo', 'example', {})",
            "execlp('echo', 'echo', 'example')",
            "execlpe('echo', 'echo', 'example', {})",
            "execv('echo', ['echo', 'example'])",
            "execve('echo', ['echo', 'example'], {})",
            "execvp('echo', ['echo', 'example'])",
            "execvpe('echo', ['echo', 'example'], {})",
            "spawnl(0, 'echo', 'echo', 'example')",
            "spawnle(0, 'echo', 'echo', 'example', {})",
            "spawnlp(0, 'echo', 'echo', 'example')",
            "spawnlpe(0, 'echo', 'echo', 'example', {})",
            "spawnv(0, 'echo', ['echo', 'example'])",
            "spawnve(0, 'echo', ['echo', 'example'], {})",
            "spawnvp(0, 'echo', ['echo', 'example'])",
            "spawnvpe(0, 'echo', ['echo', 'example'], {})",
            "posix_spawn('echo', ['echo', 'example'], {})",
            "posix_spawnp('echo', ['echo', 'example'], {})",
            "fork()",
            "forkpty()",
            "startfile('report.txt')",
            "_execvpe('echo', ['echo', 'example'], {})",
            "_spawnvef(0, 'echo', ['echo', 'example'], {}, os.execve)",
        ],
    )
    def test_process_call_rejected(self, server, call):
        ok, message = server.validate_code(f"import os\nos.{call}")
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "popen('echo example')",
            "from os import popen as launch\nlaunch('echo example')",
            "import os as operations\nlaunch = operations.popen\nlaunch('echo example')",
            "from os import *\npopen('echo example')",
            "import posix\nposix.execve('echo', ['echo'], {})",
            "from posix import fork as launch\nlaunch()",
            "from posix import *\nposix_spawnp('echo', ['echo'], {})",
            "import nt as operations\noperations.spawnve(0, 'echo', ['echo'], {})",
            "from nt import *\nstartfile('report.txt')",
            "import os\nlaunch = os._execvpe\nlaunch('echo', ['echo'], {})",
            "import glob\nlaunch = glob.os.popen\nlaunch('echo example')",
        ],
    )
    def test_aliases_and_native_modules_rejected(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize("target", ["os.popen if enabled else print", "os.popen or print", "launch := os.popen"])
    def test_expression_resolved_process_targets_rejected(self, server, target):
        ok, message = server.validate_code(f"import os\n({target})('example')")
        assert ok is False
        assert "not allowed" in message.lower()

    def test_expression_target_preserves_callable_family(self, server):
        code = "from pathlib import Path\n(Path('tmp').glob if enabled else print)('*')"
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "receiver",
        [
            "os if condition else workflow",
            "workflow if condition else os",
            "os or workflow",
            "operations := os",
            "glob.os",
            "pathlib.os",
        ],
    )
    def test_module_receiver_expressions_rejected(self, server, receiver):
        code = f"import os, glob, pathlib\n({receiver}).popen('example')"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "receiver",
        [
            "workflow if condition else other",
            "workflow or other",
            "operations := workflow",
            "library.os",
            "os if condition else workflow",
        ],
    )
    def test_unresolved_receiver_expressions_are_screened(self, server, receiver):
        code = f"import library\nimport library as os\n({receiver}).popen('example')"
        assert server.validate_code(code)[0] is False

    @pytest.mark.skipif(os.name != "posix", reason="POSIX wildcard exports")
    @pytest.mark.parametrize("module, name", [("os", "startfile"), ("posix", "spawnv"), ("posix", "spawnve")])
    def test_wildcard_import_preserves_nonexported_helpers(self, server, module, name):
        code = f"def {name}(value):\n    return value\nfrom {module} import *\n{name}(1)"
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize("name", ["system", "spawnv"])
    def test_os_wildcard_import_shadows_exported_helpers(self, server, name):
        code = f"def {name}(value):\n    return value\nfrom os import *\n{name}(1)"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "definition",
        [
            "def popen(value):\n    return value",
            "async def popen(value):\n    return value",
            "popen = lambda value: value",
            "popen: object = lambda value: value",
            "def popen(value):\n    return popen(value - 1) if value else value",
        ],
    )
    def test_unconditional_helper_supersedes_earlier_wildcard(self, server, definition):
        assert server.validate_code(f"from os import *\n{definition}\npopen(1)") == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from os import *\nif enabled:\n    def popen(value):\n        return value\npopen(1)",
            "from os import *\ndef popen(value):\n    return value\nfrom os import *\npopen(1)",
            "from os import *\ndef popen(value):\n    return value\npopen = unknown\npopen(1)",
            "from os import *\ndef popen(value=popen(1)):\n    return value\npopen(1)",
        ],
    )
    def test_wildcard_helper_override_must_be_proven(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize("loop", ["for iteration in range(2):", "while ready:"])
    def test_loop_wildcard_cannot_establish_deferred_helper_binding(self, server, loop):
        code = (
            "callbacks = []\n"
            f"{loop}\n"
            "    from os import *\n"
            "    if callbacks:\n"
            "        callbacks[0]()\n"
            "    def popen(value):\n"
            "        return value\n"
            "    callbacks.append(lambda: popen('example'))"
        )
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize("suite", ["if enabled:", "for item in values:"])
    def test_module_wildcard_override_can_coexist_with_nested_helpers(self, server, suite):
        code = (
            "from os import *\n"
            "def popen(value):\n"
            "    return value\n"
            f"{suite}\n"
            "    def popen(value):\n"
            "        return value\n"
            "popen(1)"
        )
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nvalue = os.getenv('WORKBENCH_TEST')",
            "import os\npaths = os.get_exec_path({})",
            "import os\nname = os.path.basename('data.csv')",
            "def popen(value):\n    return value\npopen(1)",
            "import my_module as os\nos.popen('example')",
            "def popen(value):\n    return value\nfrom posix import *\npopen(1)",
            "def spawnl(value):\n    return value\nfrom nt import *\nspawnl(1)",
            "def startfile(value):\n    return value\nfrom posix import *\nstartfile(1)",
            "def fork(value):\n    return value\nfrom nt import *\nfork(1)",
            "def _execvpe(value):\n    return value\nfrom os import *\n_execvpe(1)",
        ],
    )
    def test_permitted_utilities_and_local_helpers_remain_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize("call", ["popen('echo example')", "fork()", "spawnvp(0, 'echo', ['echo'])"])
    async def test_rejected_before_kernel_execution(self, server, monkeypatch, call):
        execute = AsyncMock()
        monkeypatch.setattr(server.session_manager, "execute_code_for_session", execute)

        result = await server._execute_code(f"import os\nos.{call}", timeout=10)

        assert result.success is False
        assert "not allowed" in result.error.lower()
        execute.assert_not_awaited()


# =====================================================================
# Dynamic imports, native loaders, and indirect callable lookup
# =====================================================================


class TestDynamicCallableValidation:
    @pytest.mark.parametrize(
        "code",
        [
            "import importlib\nsp = importlib.import_module('sub' + 'process')\nsp.run(['echo', 'example'])",
            "import ctypes\nctypes.CDLL(None).system(b'echo example')",
            "import os\nvars(os)['system']('echo example')",
            "import glob\nkey = 'os'\nvars(glob)[key].system('example')",
            "import os\nlookup = vars(os).get\nlookup('system')('example')",
            "import os\nwrapper = {'module': vars(os)}\nwrapper['module']['system']('example')",
            "get_ipython().system('echo example')",
            "from IPython import get_ipython as shell\nshell().system('echo example')",
            "__builtins__['exec']('print(1)')",
        ],
    )
    async def test_rejected_before_kernel_execution(self, server, monkeypatch, code):
        execute = AsyncMock()
        monkeypatch.setattr(server.session_manager, "execute_code_for_session", execute)

        result = await server._execute_code(code, timeout=10)

        assert result.success is False
        assert "not allowed" in result.error.lower()
        execute.assert_not_awaited()

    @pytest.mark.parametrize(
        "code",
        [
            "import importlib\nsp = importlib.import_module('sub' + 'process')\nsp.run(['echo', 'example'])",
            "import ctypes\nctypes.CDLL(None).system(b'echo example')",
            "importlib.import_module('sub' + 'process')",
            "loader = importlib.import_module\nloader('subprocess')",
            "ctypes.CDLL(None).system(b'echo example')",
            "loader = ctypes.CDLL\nloader(None).system(b'echo example')",
            "_ctypes.dlopen(None)",
            "import os\nvars(os)['system']('echo example')",
            "import os as operations\nnamespace = vars(operations)\nrun = namespace['sys' + 'tem']\nrun('echo example')",
            "import os\nnamespace = os.__dict__\nrun = namespace[name]\nrun('echo example')",
            "import os\nvars(os).get('system')('echo example')",
            "import os\nvars(os)['system'].__call__('echo example')",
            "import os\nrun = vars(os)['system'].__call__\nrun('echo example')",
            "import os\nnamespace = vars(os)\nrun = namespace.get(name)\nrun('echo example')",
            "import os\nos.__dict__.__getitem__('system')('echo example')",
            "import os\nnamespace = vars\nnamespace(os)['system']('echo example')",
            "from builtins import vars as namespace\nnamespace(os)['system']('echo example')",
            "import builtins\nbuiltins.__dict__['eval']('1 + 1')",
            "import builtins\nbuiltins.eval('1 + 1')",
            "import builtins\nbuiltins.eval.__call__('1 + 1')",
            "from builtins import eval as run\nrun('1 + 1')",
            "run = eval\nrun('1 + 1')",
            "import os\n{'run': os.system}['run']('echo example')",
            "import os\n{'run': os.system}.get('run')('echo example')",
            "import os\nfunctions = [os.system]\nrun = functions[0]\nrun('echo example')",
            "import os\n(os if enabled else other).system('echo example')",
            "from pathlib import Path\nPath('tmp').iterdir()",
        ],
    )
    def test_restricted_callable_provenance_is_not_lost(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("attributes = vars(record)\nprint(attributes['name'])", True),
            ("{'run': lambda value: value + 1}['run'](2)", True),
            ("{'run': lambda value: value + 1}.get('run')(2)", True),
            ("handlers[name](value)", True),
            ("import os\nvars(os)['getenv']('HOME')", True),
            ("import os\nnamespace = vars(os)\nnamespace.get('getenv')('HOME')", True),
            ("import os\nprint(vars(os)['name'])", True),
            ("import os\nname = os.environ['HOME']\nprint(name.replace('_', '-'))", False),
            ("import os\nname = os.environ.get('HOME')\nprint(name.replace('_', '-'))", False),
            ("import os\nname = vars(os)['environ']['HOME']\nprint(name.replace('_', '-'))", False),
            ("df.rename(columns={'old': 'new'})", False),
            ("from pathlib import Path\nPath('tmp').glob('*.csv')", True),
            ("import my_module as ctypes\nctypes.CDLL(None).system(b'example')", False),
            ("from my_module import import_module\nimport_module('resource')", True),
            ("import builtins\nbuiltins.len([1, 2])", True),
            ("def ctypes(value):\n    return value\nctypes(1)", True),
        ],
    )
    def test_ordinary_introspection_and_dispatch_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize("module", ["glob", "pathlib"])
    @pytest.mark.parametrize("namespace", ["vars({module})", "{module}.__dict__"])
    def test_dynamic_namespace_keys_retain_reexport_policy(self, server, module, namespace):
        code = f"import {module}\nkey = 'os'\n{namespace.format(module=module)}[key].system('example')"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize("accessor", ["get", "__getitem__"])
    @pytest.mark.parametrize("invocation", ["lookup('system')", "lookup.__call__('system')"])
    def test_bound_namespace_accessors_retain_callable_policy(self, server, accessor, invocation):
        code = f"import os\nlookup = vars(os).{accessor}\n{invocation}('example')"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nlookup = {'lookup': vars(os).get}.get('lookup')\nlookup('system')('example')",
            "import os\nhandlers = {'lookup': vars(os).get}\nfetch = handlers.get\nlookup = fetch('lookup')\nlookup('system')('example')",
            "import os\nlookup = {'lookup': vars(os).__getitem__}.__getitem__('lookup')\nlookup('system')('example')",
            "import os\nlookup = [vars(os).get].__getitem__(0)\nlookup('system')('example')",
            "import os\nwrapper = {'level': {'lookup': vars(os).get}}\nlookup = wrapper.get('level').get('lookup')\nlookup('system')('example')",
            "import os\nlookup = {'lookup': vars(os).get}.get('lookup')\nlookup('__missing__', os.system)('example')",
        ],
    )
    def test_stored_namespace_accessors_retain_lookup_boundaries(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("import os\nlookup = {'lookup': vars(os).get}.get('lookup')\nlookup('getenv')('HOME')", True),
            ("import os\nlookup = {'lookup': vars(os).get}.get('lookup')\nlookup('__name__').replace('_', '-')", False),
        ],
    )
    def test_stored_namespace_accessors_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize("name", ["system", "walk", "remove"])
    @pytest.mark.parametrize("wrapper", ["__call__", "__call__.__call__"])
    def test_wrapped_bare_calls_preserve_cross_cell_restrictions(self, server, name, wrapper):
        assert server.validate_code(f"from os import {name}") == (True, None)

        ok, message = server.validate_code(f"{name}.{wrapper}('example')")

        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nvars(os).get('__missing__', os.system)('example')",
            "import os\nlookup = vars(os).get\nlookup('__missing__', os.system)('example')",
            "import os\nvars(os).get.__call__('__missing__', os.system)('example')",
            "import os\nvars(os).get('__missing__', vars(os))['system']('example')",
        ],
    )
    def test_namespace_lookup_defaults_retain_callable_policy(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("def walk(value):\n    return value\nwalk.__call__(1)", True),
            ("remove = lambda value: value\nremove.__call__.__call__(1)", True),
            ("frame.rename.__call__(columns={'old': 'new'})", False),
            ("from pathlib import Path\nPath('data').glob.__call__('*.csv')", True),
            ("import os\nvars(os).get('name', 'unknown').replace('_', '-')", False),
            ("import os\nlookup = vars(os).get\nlookup('getenv', lambda name: None)('HOME')", True),
        ],
    )
    def test_callable_wrappers_and_safe_lookup_defaults_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("import os\nfor key in vars(os):\n    print(key.replace('_', '-'))", False),
            ("import os\nnamespace = os.__dict__\nfor key in namespace:\n    print(key.replace('_', '-'))", False),
            ("import os\n[key.replace('_', '-') for key in vars(os)]", False),
            ("import os\nnamespace = {**vars(os)}\n[key.replace('_', '-') for key in namespace]", False),
            (
                "import os\nwrappers = [vars(os)]\nfor namespace in wrappers:\n    for key in namespace:\n        print(key.replace('_', '-'))",
                False,
            ),
            ("import os\nkey, *others = vars(os)\nprint(key.replace('_', '-'), others[0].replace('_', '-'))", False),
        ],
    )
    def test_namespace_key_iteration_respects_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            (
                "import os\nhandlers = {'namespace': vars(os)}\nfor key in handlers:\n    print(key.replace('_', '-'))",
                False,
            ),
            ("import os\nhandlers = {'module': os}\n[key.replace('_', '-') for key in handlers]", False),
            (
                "import os\nhandlers = {'namespace': vars(os)}\ncopy = {**handlers}\nfor key in copy:\n    print(key.replace('_', '-'))",
                False,
            ),
            ("import os\nkeys = [*vars(os)]\nkeys[0].replace('_', '-')", False),
            ("import os\nkeys = (*vars(os),)\nkeys[0].replace('_', '-')", False),
            ("import os\nhandlers = {'namespace': vars(os)}\nkeys = [*handlers]\nkeys[0].replace('_', '-')", False),
            ("import IPython.display\nattributes = vars(IPython.display)\nprint(attributes['__name__'])", True),
            ("import IPython.display\nattributes = IPython.display.__dict__\nprint(attributes['__name__'])", True),
            ("import IPython.display as rich\nattributes = vars(rich)\nprint(attributes['__name__'])", True),
            ("import IPython.display\nfor key in vars(IPython.display):\n    print(key.replace('_', '-'))", False),
        ],
    )
    def test_mapping_keys_expansion_and_submodule_inspection_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nhandlers = {'run': os.system}\ncopy = {**handlers}\ncopy['run']('example')",
            "import os\nhandlers = {os.system: 'value'}\nfor handler in handlers:\n    handler('example')",
            "import os\nhandlers = [vars(os).get]\ncopy = [*handlers]\ncopy[0]('system')('example')",
            "import IPython.core.getipython as api\nnamespace = vars(api)\nnamespace['get_ipython']()",
            "import IPython.core.getipython as api\nnamespace = vars(api)\nnamespace[name]()",
            "import IPython.display\nnamespace = vars(IPython.display)\nnamespace['__builtins__']['eval']('1 + 1')",
        ],
    )
    def test_container_roles_and_submodule_inspection_retain_restrictions(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "traversal",
        [
            "for handler in handlers.values():\n    handler('example')",
            "for key, handler in handlers.items():\n    handler('example')",
            "handler, = handlers.values()\nhandler('example')",
            "(key, handler), = handlers.items()\nhandler('example')",
            "for pair in handlers.items():\n    pair[-1]('example')",
            "fetch = handlers.items\nfor key, handler in fetch():\n    handler('example')",
            "fetch = {'fetch': handlers.values}.get('fetch')\nfor handler in fetch():\n    handler('example')",
            "for *keys, handler in handlers.items():\n    handler('example')",
            "for key, *callbacks in handlers.items():\n    callbacks[0]('example')",
        ],
    )
    def test_mapping_views_retain_callable_restrictions(self, server, traversal):
        code = "import os\nhandlers = {'run': os.system}\n" + traversal
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            (
                "import os\nhandlers = {'run': os.system}\nfor key, handler in handlers.items():\n    print(key.replace('_', '-'), handler.__name__)",
                False,
            ),
            (
                "import os\nhandlers = {'read': os.getenv}\nfor key, handler in handlers.items():\n    print(key.replace('_', '-'), handler('HOME'))",
                False,
            ),
            (
                "import os\nhandlers = {'run': os.system}\nfor key in handlers.keys():\n    print(key.replace('_', '-'))",
                False,
            ),
            (
                "import os\nhandlers = {'run': os.system}\nfor *keys, handler in handlers.items():\n    print(keys[0].replace('_', '-'))",
                False,
            ),
            (
                "import os\nhandlers = {'read': os.getenv}\nfor key, *callbacks in handlers.items():\n    print(key.replace('_', '-'), callbacks[0]('HOME'))",
                False,
            ),
            (
                "import os\nhandlers = {'namespace': vars(os)}\nfor key, namespace in handlers.items():\n    namespace['getenv']('HOME')",
                True,
            ),
            (
                "import pandas as pd\nimport numpy as np\nframe = pd.DataFrame({'x': np.arange(3)})\nfor name, column in frame.items():\n    print(name.replace('_', '-'), column.mean())",
                False,
            ),
        ],
    )
    def test_mapping_views_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "reference",
        [
            "invoke(vars(api)[key])",
            "invoke(api.__dict__.get(key))",
            "candidate = vars(api)[key]\ninvoke(candidate)",
            "invoke(vars(api).items())",
        ],
    )
    def test_dynamic_control_module_references_remain_restricted(self, server, reference):
        code = "import IPython.core.getipython as api\nkey = 'get_ipython'\n" + reference
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import IPython.display as rich\nkey = 'display'\ninspect(vars(rich)[key])",
            "import IPython.core.display as rich\nkey = 'HTML'\ninspect(vars(rich)[key])",
            "import IPython.core.getipython as api\nnamespace = vars(api)\nprint(namespace['__name__'])",
            "import IPython.display as rich\ninspect(vars(rich).items())",
        ],
    )
    def test_dynamic_public_module_inspection_remains_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        ("setup", "module"),
        [
            ("import IPython.core.getipython", "IPython.core.getipython"),
            ("import IPython as ip", "ip.core.getipython"),
            ("from IPython import core", "core.getipython"),
            ("import IPython.core as core\napi = vars(core)['getipython']", "api"),
            ("import IPython.core as core\napi = vars(core).get('getipython')", "api"),
        ],
    )
    def test_qualified_control_module_identity_is_preserved(self, server, setup, module):
        code = setup + f"\nkey = 'get_ipython'\ninvoke(vars({module})[key])"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "setup, accepted",
        [
            ("import IPython.core.display\napi = IPython.core.display", False),
            ("import IPython.core as core\napi = vars(core)['display']", False),
        ],
    )
    def test_qualified_public_module_inspection_respects_receiver_policy(self, server, setup, accepted):
        code = setup + "\nkey = 'HTML'\ninspect(vars(api)[key])\nprint(api.__name__.replace('_', '-'))"
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nvars(os).get.__call__('system')('example')",
            "import os\nlookup = vars(os).get\nother = lookup\nother('system')('example')",
            "import os\nwrapper = {'module': vars(os)}\nwrapper['module']['system']('example')",
            "import os\nwrapper = [os.__dict__]\nwrapper[0].get('system')('example')",
            "import os\nwrapper = ({'module': vars(os)},)\nwrapper[0]['module']['system']('example')",
            "import os\n{'module': vars(os)}['module']['system']('example')",
            "import os\nwrappers = [vars(os)]\nfor namespace in wrappers:\n    namespace['system']('example')",
            "import os\nwrappers = [vars(os)]\n[namespace['system']('example') for namespace in wrappers]",
        ],
    )
    def test_stored_namespace_and_accessor_provenance(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nwrappers = [vars(os)]\nnamespace, = wrappers\nnamespace['system']('example')",
            "import os\nwrappers = [[vars(os)]]\n(namespace,), = wrappers\nnamespace['system']('example')",
            "import os\nwrappers = [[vars(os)]]\nfor namespace, in wrappers:\n    namespace['system']('example')",
            "import os\nwrappers = [vars(os)]\nfor namespace, in [wrappers]:\n    namespace['system']('example')",
            "import os\nwrappers = [[vars(os)]]\n[namespace['system']('example') for namespace, in wrappers]",
            "import os\nwrappers = [[vars(os)]]\n(*namespaces,), = wrappers\nnamespaces[0]['system']('example')",
            "import os\nwrappers = [vars(os)]\nnamespace, = [*wrappers]\nnamespace['system']('example')",
            "import os\nwrappers = [[vars(os)]]\nfor namespace, in [*wrappers]:\n    namespace['system']('example')",
        ],
    )
    def test_stored_container_unpacking_retains_namespace_policy(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nnamespace = {**vars(os)}\nnamespace['system']('example')",
            "import os\nnamespace = {'label': 'value', **os.__dict__}\nnamespace['system']('example')",
            "import os\noriginal = vars(os)\nnamespace = {**original}\nnamespace.get('system')('example')",
            "import os\nwrapper = {**{'module': vars(os)}}\nwrapper['module']['system']('example')",
            "import os\n{**vars(os)}['system']('example')",
        ],
    )
    def test_mapping_unpacking_retains_namespace_policy(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("import os\nwrappers = [[vars(os)]]\n(namespace,), = wrappers\nnamespace['getenv']('HOME')", True),
            ("import os\nwrappers = [[vars(os)]]\nfor namespace, in wrappers:\n    namespace['getenv']('HOME')", True),
            ("import os\nwrappers = [[vars(os)]]\n(*namespaces,), = wrappers\nnamespaces[0]['getenv']('HOME')", True),
            ("import os\nnamespace = {**vars(os)}\nprint(namespace['name'].replace('posix', 'unix'))", False),
            ("import os\nnamespace = {'label': 'value', **vars(os)}\nnamespace['getenv']('HOME')", True),
            ("import os\nwrapper = {**{'module': vars(os)}}\nwrapper['module']['getenv']('HOME')", True),
            ("import os\nwrappers = [vars(os)]\nnamespace, = [*wrappers]\nnamespace['getenv']('HOME')", True),
        ],
    )
    def test_unpacking_respects_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("import builtins\nbuiltins.str.replace('a_b', '_', '-')", False),
            ("import builtins\nbuiltins.set.remove({1, 2}, 1)", False),
            ("from builtins import str as text\ntext.replace('a_b', '_', '-')", False),
            ("from builtins import set as values\nvalues.remove({1, 2}, 1)", False),
            ("import os\nname = vars(os)['name']\nprint(name.replace('posix', 'unix'))", False),
            ("import os\nname = os.__dict__.get('name')\nprint(name.replace('posix', 'unix'))", False),
            ("import os\nlookup = vars(os).get.__call__\nlookup('getenv')('HOME')", True),
            ("import os\nwrapper = {'module': vars(os)}\nwrapper['module']['getenv']('HOME')", True),
            ("import os\nwrapper = [vars(os)]\nprint(wrapper[0]['name'].replace('posix', 'unix'))", False),
        ],
    )
    def test_namespace_and_builtin_data_operations_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("import os\nos.__name__.replace('os', 'system')", False),
            ("import builtins\nbuiltins.__name__.replace('builtins', 'core')", False),
            ("import os\nlabel = os.__name__\nlabel.replace('_', '-')", False),
            ("from os import __name__ as label\nlabel.replace('_', '-')", False),
            ("import os\nvars(os)['__name__'].replace('_', '-')", False),
            ("import os\nos.__dict__.get('__name__').replace('_', '-')", False),
            ("import glob\nglob.__doc__.replace('Filename', 'Path')", False),
            ("import pathlib\npathlib.__package__.replace('_', '-')", False),
            ("import os\nos.__file__.replace('_', '-')", False),
        ],
    )
    def test_module_metadata_string_operations_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nvalue = os.__name__ if enabled else os.system\nvalue('example')",
            "from os import __name__ as value\nimport os\nvalue = os.system\nvalue('example')",
            "import builtins\nvalue = builtins.__name__ if enabled else builtins.eval\nvalue('1 + 1')",
        ],
    )
    def test_module_metadata_does_not_clear_restricted_callable_provenance(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import glob\nwrapper = vars(glob)\nwrapper = [wrapper]\nwrapper[0]['os'].system('example')",
            "import os\nwrapper = vars(os)\nwrapper = [wrapper.get]\nwrapper[0]('system')('example')",
            "import IPython.core.getipython as api\nwrapper = api\nwrapper = vars(wrapper)\nwrapper['get_ipython']()",
            "import os\nwrapper = os.system\nwrapper = {wrapper: 1}\nfor handler in wrapper:\n    handler('example')",
            "import os\nwrapper = vars(os)\nwrapper = {'namespace': wrapper}.values()\nfor namespace in wrapper:\n    namespace['system']('example')",
            "import os\nwrapper = {'run': os.system}\nwrapper = {'run': wrapper['run']}.items()\nfor key, handler in wrapper:\n    handler('example')",
            "import IPython.core.getipython as api\nkey = 'get_ipython'\nwrapper = api\nwrapper = vars(wrapper)[key]\ninvoke(wrapper)",
            "import IPython.core as core\nwrapper = core\nwrapper = wrapper.getipython\nwrapper = vars(wrapper)['getipython']\nkey = 'get_ipython'\ninvoke(vars(wrapper)[key])",
        ],
    )
    def test_self_referential_namespace_container_propagation_is_bounded(self, server, monkeypatch, code):
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def bounded_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            assert resolutions < 256
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", bounded_resolve)
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        ("module", "use"),
        [
            ("os", "for handler in wrapper:\n    handler('example')"),
            ("builtins", "for handler in wrapper:\n    handler('example')"),
            ("IPython.core.getipython", "for handler in wrapper:\n    handler('example')"),
            ("os", "import builtins\nwrapper = builtins\nwrapper.eval('1 + 1')"),
        ],
    )
    def test_mixed_role_namespace_propagation_has_bounded_work(self, server, monkeypatch, module, use):
        container_sources = code_execution._container_sources
        visits = 0

        def bounded_sources(sources, *args, **kwargs):
            nonlocal visits
            visits += len(sources)
            assert visits < 4096
            return container_sources(sources, *args, **kwargs)

        monkeypatch.setattr(code_execution, "_container_sources", bounded_sources)
        code = (
            f"import {module} as api\nwrapper = vars(api)\nwrapper = [wrapper]\n"
            "wrapper = {'value': wrapper}\nwrapper = {wrapper: 1}\nwrapper = wrapper.items()\n" + use
        )
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    def test_public_namespace_lookup_propagation_is_bounded(self, server, monkeypatch):
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def bounded_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            assert resolutions < 256
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", bounded_resolve)
        code = "import IPython.display as api\nkey = 'HTML'\nwrapper = api\nwrapper = vars(wrapper)[key]\nprint(wrapper.__name__)"

        assert server.validate_code(code) == (True, None)

    def test_reverse_namespace_alias_propagation_is_bounded(self, server, monkeypatch):
        length = 128
        code = (
            "namespace = vars(os)\n"
            + "\n".join(f"alias{i} = alias{i + 1}" for i in range(length))
            + f"\nalias{length} = namespace['system']\nalias0('echo example')"
        )
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def counted_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", counted_resolve)
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()
        assert resolutions <= 16 * (length + 1)


# =====================================================================
# Kernel control access
# =====================================================================


class TestKernelControlValidation:
    @pytest.mark.parametrize("module", ["builtins", "IPython"])
    @pytest.mark.parametrize("alias", ["", " as namespace"])
    async def test_control_namespace_imports_rejected_before_execution(self, server, monkeypatch, module, alias):
        execute = AsyncMock()
        monkeypatch.setattr(server.session_manager, "execute_code_for_session", execute)

        code = f"from {module} import __dict__{alias}"
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

        result = await server._execute_code(code, timeout=10)

        assert result.success is False
        assert "not allowed" in result.error.lower()
        execute.assert_not_awaited()

    @pytest.mark.parametrize(
        "code",
        [
            "get_ipython().system('echo example')",
            "get_ipython().getoutput('echo example')",
            "get_ipython().run_line_magic('system', 'echo example')",
            "get_ipython().run_cell('print(1)')",
            "accessor = get_ipython\naccessor().system('echo example')",
            "invoke(get_ipython)",
            "from IPython import get_ipython as accessor\naccessor().system('echo example')",
            "from IPython.core.getipython import get_ipython as accessor\naccessor()",
            "import IPython as ip\nip.get_ipython().system('echo example')",
            "import IPython\naccessor = IPython.get_ipython\ninvoke(accessor)",
            "from builtins import get_ipython as accessor\naccessor()",
            "import builtins\nvars(builtins)['get_ipython']().system('echo example')",
            "import IPython\nvars(IPython)['get_ipython']().system('echo example')",
            "import IPython\nnamespace = vars(IPython)\nnamespace.get('get_' + 'ipython')()",
            "import IPython\nIPython.__dict__[name]().system('echo example')",
            "import IPython\ninvoke(IPython.__dict__['get_ipython'])",
            "import IPython\ninvoke(vars(IPython).get('get_ipython'))",
            "import builtins\nnamespace = builtins.__dict__",
            "import IPython\nnamespace = vars(IPython)",
            "__builtins__['exec']('print(1)')",
            "__builtins__.eval('1 + 1')",
            "namespace = __builtins__\ninvoke(namespace['exec'])",
            "namespace = __builtins__\nnamespace.get('compile')('1 + 1', '<input>', 'eval')",
        ],
    )
    def test_control_access_and_references_rejected(self, server, code):
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code, accepted",
        [
            ("from IPython.display import display, HTML\ndisplay(HTML('<b>ready</b>'))", True),
            ("import IPython.display as rich\nrich.display(rich.HTML('ready'))", True),
            ("import IPython\nprint(IPython.__version__)", True),
            ("import builtins\nbuiltins.len([1, 2])", True),
            ("attributes = vars(record)\nprint(attributes['name'])", True),
            ("make_frame().rename(columns={'old': 'new'})", False),
            ("from my_module import __dict__ as namespace", True),
            ("from builtins import dict as namespace", True),
            ("from IPython.display import display as namespace", True),
        ],
    )
    def test_public_display_and_domain_operations_respect_receiver_policy(self, server, code, accepted):
        ok, error = server.validate_code(code)
        assert ok is accepted
        if accepted:
            assert error is None
        else:
            assert "not allowed" in error.lower()

    def test_operator_can_override_accessor_policy(self, server, monkeypatch):
        monkeypatch.setattr(server, "_BLOCKED_DANGEROUS_CALLS", server._BLOCKED_DANGEROUS_CALLS - {"get_ipython"})
        assert server.validate_code("get_ipython().system('echo example')")[0] is False
        monkeypatch.setattr(server, "_BLOCKED_FS_CALLS", server._BLOCKED_FS_CALLS - {"system"})
        assert server.validate_code("get_ipython().system('echo example')") == (True, None)

    @pytest.mark.parametrize(
        "code", ["__builtins__['exec']('print(1)')", "alias = __builtins__\nalias['eval']('1 + 1')"]
    )
    def test_interpreter_builtins_restricted_without_accessor_policy(self, server, monkeypatch, code):
        monkeypatch.setattr(server, "_BLOCKED_DANGEROUS_CALLS", server._BLOCKED_DANGEROUS_CALLS - {"get_ipython"})
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()


# =====================================================================
# Blocked filesystem calls
# =====================================================================


class TestBlockedFilesystemCalls:
    @pytest.mark.parametrize(
        "code",
        [
            "os.listdir('.')",
            "os.scandir('/tmp')",
            "os.walk('/tmp')",
            "os.getcwd()",
            "os.chdir('/tmp')",
            "os.system('ls')",
            "os.remove('/tmp/foo')",
            "os.unlink('/tmp/foo')",
            "os.rmdir('/tmp/foo')",
            "os.rename('/tmp/a', '/tmp/b')",
            "os.symlink('/tmp/a', '/tmp/b')",
            "os.readlink('/tmp/a')",
            "glob.glob('*')",
            "glob.iglob('*')",
            # Tainted: p traces back to pathlib.Path
            "from pathlib import Path\np = Path('/tmp')\np.iterdir()",
            "from pathlib import Path\np = Path('/tmp')\np.rglob('*')",
            "import pathlib\np = pathlib.Path('/tmp')\np.iterdir()",
            # Taint propagation: q traces back to p which traces back to Path
            "from pathlib import Path\np = Path('/tmp')\nq = p\nq.iterdir()",
        ],
    )
    def test_blocked_call_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "expression",
        [
            "Path('tmp') / 'child'",
            "'child' / Path('tmp')",
            "Path('tmp').joinpath('child')",
            "Path('tmp').resolve()",
            "Path('tmp').with_suffix('.csv')",
            "Path('tmp').parents[0]",
            "Path.from_uri('file:///tmp/example')",
        ],
    )
    @pytest.mark.parametrize("assigned", [False, True])
    def test_known_path_operations_preserve_receiver_family(self, server, expression, assigned):
        call = f"child = {expression}\nchild.iterdir()" if assigned else f"({expression}).iterdir()"
        ok, message = server.validate_code(f"from pathlib import Path\n{call}")
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "open('/tmp/data.csv')",
            "Path('/tmp/data.csv').read_text()",
            "df.to_csv('/tmp/output.csv')",
            "print(len(data))",
            "result = [x for x in range(10)]",
            "from pathlib import Path\nPath('tmp').read_text().replace('a', 'b')",
        ],
    )
    def test_allowed_call_accepted(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is True

    @pytest.mark.parametrize(
        "code",
        [
            "__import__('subprocess')",
            "eval('__import__(\\'subprocess\\')')",
            "exec('print(123)')",
            "compile('print(1)', '<x>', 'exec')",
            "getattr(os, 'system')('ls')",
            "from os import path as eval\neval('value')",
            "factory().getattr('name')",
            "helpers.eval('value')",
            "import other_library as re\nre.compile('example')",
            "re = provider\nre.compile('example')",
            "def run(re):\n    return re.compile('example')",
            "import re\nre.compile = compile\nre.compile('example')",
        ],
    )
    def test_dangerous_metaprogramming_calls_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    def test_imported_non_system_module_same_method_name_allowed(self, server):
        ok, msg = server.validate_code(
            """
import my_module
my_module.listdir('/tmp')
"""
        )
        assert ok is True

    def test_aliased_os_module_call_still_blocked(self, server):
        ok, msg = server.validate_code(
            """
import os as system_ops
system_ops.listdir('/tmp')
"""
        )
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize("name", ["walk", "remove", "replace"])
    @pytest.mark.parametrize(
        "definition",
        [
            "def {name}(obj):\n    return [obj]",
            "async def {name}(obj):\n    return [obj]",
            "{name} = lambda obj: [obj]",
        ],
    )
    def test_local_filesystem_named_helper_allowed(self, server, name, definition):
        code = definition.format(name=name) + f"\n{name}(1)"
        assert server.validate_code(code) == (True, None)

    def test_nested_recursive_walk_helper_allowed(self, server):
        assert server.validate_code(
            """
def collect(obj):
    def walk(value, prefix=''):
        if isinstance(value, dict):
            return [walk(item, key) for key, item in value.items()]
        return [(prefix, value)]
    return walk(obj)
collect({'cost': 1})
"""
        ) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "'a'.replace('a', 'b')",
        ],
    )
    def test_non_filesystem_method_call_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from os import walk\nwalk('/tmp')",
            "from os import remove\nremove('/tmp/file')",
            "from os import replace\nreplace('/tmp/a', '/tmp/b')",
            "from os import walk as scan\nscan('/tmp')",
            "from glob import glob as find\nfind('*')",
            "from glob import iglob\niglob('*')",
            "from os import *\nwalk('/tmp')",
            "from glob import *\nglob('*')",
            "import os\nwalk = os.walk\nwalk('/tmp')",
            "def walk(obj):\n    return [obj]\nfrom os import walk\nwalk('/tmp')",
        ],
    )
    def test_filesystem_function_binding_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "from os import remove\nremove('/tmp/file')\nfrom operator import add as remove",
            "from os import remove\nremove('/tmp/file')\nfrom os import getenv as remove",
            "from os import walk as scan\nscan('/tmp')\nfrom glob import escape as scan",
            "import os\nwalk: object = os.walk\nwalk('/tmp')",
            "import os\nwalk = scan = os.walk\nwalk('/tmp')",
            "import os\nwalk = scan = os.walk\nscan('/tmp')",
            "import os\nwalk, scan = os.walk, os.scandir\nwalk('/tmp')",
            "import os\nwalk = (scan := os.walk)\nwalk('/tmp')",
            "import os\n(scan := os.walk)\nscan('/tmp')",
            "from os.path import join as remove\nimport os\nremove = os.remove\nremove('/tmp/file')",
            "from os.path import join as scan\nimport os\nscan = os.remove\nscan('/tmp/file')",
            "import os\nscan = os.walk\nscan = lambda obj: [obj]\nscan('/tmp')",
            "import os\nscan = os.walk\nscan = os.scandir\nscan('/tmp')",
            "import os as source\nsource.walk('/tmp')\nimport glob as source",
            "import os\nimport glob\nsource = os\nsource = glob\nsource.walk('/tmp')",
            "import os\nfirst = os.walk\nsecond = first\nthird = second\nfourth = third\nfourth('/tmp')",
        ],
    )
    def test_filesystem_binding_provenance_preserved(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "from glob import os\nos.system('echo example')",
            "from glob import os as operations\noperations.remove('/tmp/file')",
            "from pathlib import os as operations\noperations.walk('/tmp')",
            "from glob import os as source\nwalk = source.walk\nwalk('/tmp')",
            "from random import _os as os\nos.system('echo example')",
            "import glob\noperations = glob.os\noperations.system('echo example')",
        ],
    )
    def test_filesystem_module_reexport_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nsystem = os.system if True else None\nsystem('echo example')",
            "import os\nwalk = os.walk if enabled else helper\nwalk('/tmp')",
            "import os\nscan = helper if enabled else os.walk\nscan('/tmp')",
            "import os\nremove = enabled and os.remove\nremove('/tmp/file')",
            "import os\nreplace = helper or os.replace\nreplace('/tmp/a', '/tmp/b')",
            "import os\nscan = (os.walk if enabled else helper) or fallback\nscan('/tmp')",
        ],
    )
    def test_conditional_filesystem_binding_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "walk = (lambda obj: [obj]) if enabled else (lambda obj: obj)\nwalk(1)",
            "walk = (lambda obj: [obj]) or (lambda obj: obj)\nwalk(1)",
            "import my_module as os\nos.listdir('/tmp')",
        ],
    )
    def test_conditional_helpers_and_non_system_imports_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from posix import remove\nremove('/tmp/file')",
            "from nt import remove\nremove('/tmp/file')",
            "from posix import remove as erase\nerase('/tmp/file')",
            "import posix as native\nnative.remove('/tmp/file')",
            "from nt import *\nremove('/tmp/file')",
        ],
    )
    def test_native_filesystem_import_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nfor remove in [os.remove]:\n    remove('/tmp/file')",
            "import os\n[remove('/tmp/file') for remove in [os.remove]]",
            "import os\nlist(remove('/tmp/file') for remove in (os.remove,))",
            "import os\ndef run(remove=os.remove):\n    remove('/tmp/file')\nrun()",
            "import os\ndef run(*, erase=os.remove):\n    erase('/tmp/file')\nrun()",
            "import os\nrun = lambda erase=os.remove: erase('/tmp/file')\nrun()",
            "import os\nasync def run(remove=os.remove):\n    remove('/tmp/file')",
            "import os\nasync def run():\n    async for remove in operations:\n        remove('/tmp/file')\noperations = [os.remove]",
        ],
    )
    def test_loop_and_default_callable_binding_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "from pathlib import Path\np = Path('/tmp')\nfind = p.glob\nfind('*.csv')",
            "from pathlib import Path\np = Path('/tmp')\nmove = p.replace\nmove('/tmp/file')",
        ],
    )
    def test_allowed_pathlib_method_alias_accepted(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from pathlib import Path\np = Path('/tmp')\nscan = p.rglob\nscan('*')",
            "from pathlib import Path\np = Path('/tmp')\nscan = p.iterdir\nscan()",
            "from pathlib import Path\nfactory = Path.from_uri\np = factory('file:///tmp/example')\np.rglob('*')",
            "import glob\nscan = glob.glob\nscan('*')",
            "import os\nmove = os.replace\nmove('/tmp/a', '/tmp/b')",
            "import glob\nfrom pathlib import Path\np = Path('/tmp')\nscan = p.glob\nscan = glob.glob\nscan('*')",
        ],
    )
    def test_blocked_method_alias_retains_family(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\ncollect, scan = (lambda obj: [obj]), os.walk\ncollect(1)",
            "import os\n[collect, scan] = [(lambda obj: [obj]), os.walk]\ncollect(1)",
            "import os\ncollect, (scan, value) = (lambda obj: [obj]), (os.walk, 1)\ncollect(1)",
            "import os\ncollect, *scans = (lambda obj: [obj]), os.walk, os.scandir\ncollect(1)",
            "import os\n*scans, collect = os.walk, os.scandir, (lambda obj: [obj])\ncollect(1)",
            "import os\nfor collect, scan in [((lambda obj: [obj]), os.walk)]:\n    collect(1)",
            "def walk(obj):\n    return [obj]\nfrom posix import *\nwalk(1)",
        ],
    )
    def test_unrelated_helpers_do_not_inherit_filesystem_sources(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "walk(1)",
            "system('echo example')",
            "listdir('.')",
            "listdir = listdir\nlistdir('.')",
            "from my_module import walk\nwalk(1)",
            "walk(1)\ndef walk(obj):\n    return [obj]",
            "if enabled:\n    def walk(obj):\n        return [obj]\nwalk(1)",
            "def outer():\n    def walk(obj):\n        return [obj]\n    return walk(1)\nwalk(1)",
            "class Helpers:\n    def walk(obj):\n        return [obj]\nwalk(1)",
            "def walk(obj):\n    return [obj]\nwalk = unknown\nwalk(1)",
            "@unknown\ndef walk(obj):\n    return [obj]\nwalk(1)",
            "def walk(obj):\n    return [obj]\ndef run():\n    walk(1)\n    walk = lambda obj: [obj]",
            "def walk(obj):\n    return [obj]\n[walk(1) for walk in helpers]",
            "def run(remove=lambda obj: [obj]):\n    return remove(1)\nrun()",
            "import os\ndef run(walk):\n    return walk('/tmp')\nrun(os.walk)",
            "def walk(obj):\n    return [obj]\ndef mutate():\n    global walk\n    walk = unknown\nmutate()\nwalk(1)",
            "walk = lambda obj=walk(1): [obj]\nwalk(1)",
            "def run():\n    return walk(1)\nrun()\ndef walk(obj):\n    return [obj]",
            "def walk(obj):\n    return [obj]\ndef run():\n    return walk(1)\nwalk = unknown\nrun()",
            "def walk(obj):\n    return [obj]\n[(walk := unknown) for obj in values]\nwalk(1)",
            "if enabled:\n    def walk(obj):\n        return [obj]\nelse:\n    walk(1)",
        ],
    )
    def test_unproven_or_ambiguous_helper_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "def walk(obj):\n    return [obj]\ndef run():\n    return walk(1)\nrun()",
            "walk: object = lambda obj: [obj]\nwalk(1)",
            "walk = lambda obj: walk(obj - 1) if obj else []\nwalk(1)",
            "def walk(obj):\n    return [obj]\n[walk(obj) for obj in values]",
            "walk, other = (lambda obj: [obj]), 1\nwalk(1)",
            "def walk(obj):\n    return [obj]\n[walk for walk in values]\nwalk(1)",
            "if enabled:\n    def walk(obj):\n        return [obj]\n    walk(1)",
            "def run():\n    if enabled:\n        walk = lambda obj: [obj]\n        return walk(1)\nrun()",
        ],
    )
    def test_scope_matched_local_helper_allowed(self, server, code):
        assert server.validate_code(code) == (True, None)

    def test_prior_cell_filesystem_import_does_not_exempt_bare_call(self, server):
        assert server.validate_code("from os import system, listdir") == (True, None)
        ok, msg = server.validate_code("system('echo example')")
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "remove('/tmp/file')\nfrom os.path import join as remove",
            "from os.path import join as remove\nremove = unknown\nremove('/tmp/file')",
            "from os.path import join as remove\ndef run(remove):\n    remove('/tmp/file')\nrun(unknown)",
            "from os.path import join as remove\nremove('a', 'b')",
            "from pathlib import Path\np = Path('/tmp')\nwalk = p.glob\nwalk('*.csv')",
        ],
    )
    def test_alias_resolution_cannot_remove_bare_name_restriction(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\ndef scan():\n    return 1\ndef unrelated():\n    scan = os.walk\nscan()",
            "import os\ndef run():\n    scan = lambda: 1\n    return scan()\ndef unrelated():\n    scan = os.walk\nrun()",
        ],
    )
    def test_unrelated_scope_cannot_taint_proven_local_callable(self, server, code):
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "def remove(value=(lambda: remove('/tmp/file'))()):\n    return value",
            "remove, result = (lambda value: value), (lambda: remove('/tmp/file'))()",
            "remove = (lambda value: value) if (lambda: remove('/tmp/file'))() else (lambda value: value)",
            "remove = lambda value=(lambda: remove('/tmp/file'))(): value",
        ],
    )
    def test_eager_sibling_lambda_does_not_establish_recursion(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    def test_nested_lambda_in_actual_helper_body_can_recurse(self, server):
        assert server.validate_code(
            "remove = lambda value: (lambda: remove(value - 1))() if value else 0\nremove(1)"
        ) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nslots = {}\nslots[(remove := os.remove)] = lambda value: value\nremove('/tmp/file')",
            "import os\nslots = {}\nremove, slots[(remove := os.remove)] = (lambda value: value), (lambda value: value)\nremove('/tmp/file')",
            "import os\n(walk := os.walk).tag = lambda value: value\nwalk('/tmp')",
        ],
    )
    def test_target_expression_does_not_receive_assignment_value(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    def test_subscript_expression_does_not_inherit_rhs_filesystem_source(self, server):
        assert server.validate_code(
            "import os\nslots = {}\nslots[(collect := lambda value: value)] = os.walk\ncollect(1)"
        ) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "def unrelated(Path=None):\n    pass\np = Path('/tmp')\np.iterdir()",
            "def unrelated(*, Path=None):\n    pass\np = Path('/tmp')\np.rglob('*')",
            "import os\ndef unrelated(Path=os.getenv):\n    pass\np = Path('/tmp')\np.iterdir()",
        ],
    )
    def test_unrelated_binding_cannot_erase_known_constructor(self, server, code):
        assert server.validate_code("from pathlib import Path") == (True, None)
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize("blocked_call", [False, True])
    def test_reverse_alias_propagation_work_is_bounded(self, server, monkeypatch, blocked_call):
        length = 256
        code = (
            "import os\nif False:\n"
            + "\n".join(f"    alias{i} = alias{i + 1}" for i in range(length))
            + f"\n    alias{length} = os.path"
        )
        if blocked_call:
            code += "\nalias0.listdir('/tmp')"
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def counted_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", counted_resolve)
        ok, msg = server.validate_code(code)
        assert ok is not blocked_call, msg
        assert resolutions <= 4 * (length + 1)

    def test_cyclic_alias_propagation_retains_filesystem_source(self, server):
        ok, msg = server.validate_code(
            "import os\nfirst = second\nsecond = first\nsecond = os.path\nfirst.listdir('/tmp')"
        )
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "import os\nfor key in os.environ:\n    print(key.replace('_', '-'))",
            "import os\nnames = [key.replace('_', '-') for key in os.environ]",
            "import os\ndef f(name=os.sep):\n    return name.replace('a', 'b')",
            "import os\ndef f(*, name=os.pathsep):\n    return name.replace('a', 'b')",
            "import os\nf = lambda name=os.linesep: name.replace('a', 'b')",
            "import os\nfor key in os.environ: pass\nfor key in ['a_b']: print(key.replace('_', '-'))",
            "import os\nseparator = os.sep\ndef f(name=separator):\n    return name.replace('a', 'b')",
        ],
    )
    def test_unproven_loop_values_and_overridable_defaults_are_screened(self, server, code):
        assert server.validate_code(code)[0] is False

    @pytest.mark.parametrize(
        ("expression", "source", "method", "separator"),
        [
            ("{}", "os", "listdir", ","),
            ("({} if enabled else [])", "os", "listdir", ","),
            ("({} or [])", "os", "listdir", ","),
            ("(*{},)", "os", "listdir", ","),
            ("(saved := {})", "os", "listdir", ","),
            ("{}.path", "os", "listdir", ","),
            ("{}()", "Path", "iterdir", ","),
            ("{}", "Path('tmp')", "iterdir", " / "),
            ("({}).joinpath('child')", "Path('tmp')", "iterdir", " / "),
        ],
    )
    def test_aggregate_alias_propagation_work_is_bounded(
        self, server, monkeypatch, expression, source, method, separator
    ):
        length = 128
        names = [f"a{i}" for i in range(length)]
        aggregate = "(" + ",".join(names) + ",)" if separator == "," else separator.join(names)
        code = (
            f"items = {expression.format(aggregate)}\n"
            + "\n".join(f"a{i} = a{i - 1}" for i in range(length - 1, 0, -1))
            + f"\na0 = {source}\nfor item in items:\n    item.{method}('tmp')"
        )
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def counted_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", counted_resolve)
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()
        assert resolutions <= 24 * (length + 1)

    @pytest.mark.parametrize("call", ["upper()", "replace('a', 'b')"])
    def test_receiver_chain_resolution_work_is_bounded(self, server, monkeypatch, call):
        length = 64
        resolve = code_execution._resolve_rhs_sources
        resolutions = 0

        def counted_resolve(node, tainted, *args):
            nonlocal resolutions
            resolutions += 1
            return resolve(node, tainted, *args)

        monkeypatch.setattr(code_execution, "_resolve_rhs_sources", counted_resolve)
        assert server.validate_code("'value'" + f".{call}" * length) == (True, None)
        assert resolutions <= 8 * (length + 1)

    @pytest.mark.parametrize("assigned_lambda", [False, True])
    @pytest.mark.parametrize("preceding", [False, True])
    @pytest.mark.parametrize("compound", [False, True])
    def test_repeated_helper_definitions_have_bounded_position_checks(self, assigned_lambda, preceding, compound):
        length = 128
        definition = "walk = lambda value: value" if assigned_lambda else "def walk(value):\n    return value"
        call = "def g():\n    walk(1)" if assigned_lambda else "walk(1)"
        definitions = "\n".join(definition for _ in range(length))
        calls = (
            "(" + " or ".join("walk" for _ in range(length)) + ")(1)"
            if compound
            else "\n".join(call for _ in range(length))
        )
        tree = ast.parse(f"{definitions}\n{calls}" if preceding else f"{calls}\n{definitions}")
        comparisons = 0

        class CountedLine(int):
            def __lt__(self, other):
                nonlocal comparisons
                comparisons += 1
                return super().__lt__(other)

        for statement in tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.Assign)):
                statement.lineno = CountedLine(statement.lineno)
        allowed = code_execution._local_helper_target_ids(tree)
        assert len(allowed) == (length if preceding else 0)
        assert comparisons <= 8 * length

    @pytest.mark.parametrize("repeated_name", [False, True])
    def test_unpacked_helper_bindings_have_bounded_name_checks(self, repeated_name):
        length = 128
        names = ["walk" if repeated_name else f"helper{i}" for i in range(length)]
        tree = ast.parse(
            ",".join(names)
            + " = ("
            + ",".join("lambda value: value" for _ in names)
            + ")\n"
            + "\n".join(f"{name}(1)" for name in names)
        )
        comparisons = 0

        class CountedName(str):
            __hash__ = str.__hash__

            def __eq__(self, other):
                nonlocal comparisons
                comparisons += 1
                return super().__eq__(other)

        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                node.id = CountedName(node.id)
        assert len(code_execution._local_helper_target_ids(tree)) == length
        assert comparisons <= 32 * length

    @pytest.mark.parametrize("container", ["def run():", "async def run():", "class Helpers:"])
    def test_scope_body_lookup_work_is_bounded(self, container):
        length = 128
        tree = ast.parse(
            container
            + "\n    def walk(value):\n        return value\n"
            + "\n".join("    walk(1)" for _ in range(length))
        )
        visits = 0

        class CountedBody(list):
            def __iter__(self):
                nonlocal visits
                for statement in super().__iter__():
                    visits += 1
                    yield statement

            def __contains__(self, item):
                return any(statement is item for statement in self)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                node.body = CountedBody(node.body)
        visits = 0
        assert len(code_execution._local_helper_target_ids(tree)) == length
        assert visits <= 16 * (length + 1)

    @pytest.mark.parametrize(
        ("module", "call"),
        [
            ("os", "x.listdir('tmp')"),
            ("glob", "x.glob('*')"),
            ("pathlib", "p = x.Path('tmp')\np.iterdir()"),
        ],
    )
    def test_unrelated_binding_cannot_erase_implicit_module(self, server, module, call):
        ok, msg = server.validate_code(f"def unrelated({module}=None):\n    pass\nx = {module}\n{call}")
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "os.listdir('.')\nfrom pathlib import Path as os",
            "os.listdir('.')\ndef unrelated():\n    from pathlib import Path as os",
            "def unrelated():\n    from pathlib import Path as os\nos.listdir('.')",
        ],
    )
    def test_filesystem_import_cannot_erase_implicit_module_family(self, server, code):
        assert server.validate_code("import os") == (True, None)
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "listdir" in msg

    @pytest.mark.parametrize("receiver", ["os", "x"])
    def test_explicit_non_system_import_overrides_implicit_module(self, server, receiver):
        assert server.validate_code(
            f"import some_library as os\ndef unrelated(os=None):\n    pass\nx = os\n{receiver}.replace('a', 'b')"
        ) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "import os\ncollect, scan = (lambda obj: [obj]), os.walk\nscan('/tmp')",
            "import os\ncollect, (scan, value) = (lambda obj: [obj]), (os.walk, 1)\nscan('/tmp')",
            "import os\nfor collect, scan in [((lambda obj: [obj]), os.walk)]:\n    scan('/tmp')",
            "import os\noperations = ((lambda obj: [obj]), os.walk)\ncollect, scan = operations\nscan('/tmp')",
        ],
    )
    def test_unpacked_filesystem_binding_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize("name", ["iterdir", "rglob"])
    def test_pathlib_wildcard_does_not_shadow_local_method_named_helper(self, server, name):
        code = f"def {name}(obj):\n    return [obj]\nfrom pathlib import *\n{name}(1)"
        assert server.validate_code(code) == (True, None)

    @pytest.mark.parametrize(
        "code",
        [
            "from pathlib import *\np = Path('/tmp')\np.iterdir()",
            "from pathlib import *\nConstructor = Path\np = Constructor('/tmp')\np.rglob('*')",
            "from pathlib import Path as Constructor\np: object = Constructor('/tmp')\np.iterdir()",
        ],
    )
    def test_pathlib_constructor_bindings_traced(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "not allowed" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "def walk(obj):\n    return os.walk(obj)\nwalk('/tmp')",
            "walk = lambda obj: os.walk(obj)\nwalk('/tmp')",
            "def walk(obj):\n    return [obj]\nwalk('/etc/passwd')",
        ],
    )
    def test_local_helper_does_not_bypass_other_validation(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert msg is not None


# =====================================================================
# Absolute-path restriction
# =====================================================================


class TestPathRestriction:
    @pytest.mark.parametrize(
        "code",
        [
            "open('/etc/passwd')",
            "Path('/var/log/syslog')",
            "f = '/home/user/.ssh/id_rsa'",
            "read_file('/usr/local/bin/python')",
            "open('/mnt/data/output.nc')",
        ],
    )
    def test_disallowed_path_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "outside the allowed directories" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "open('/tmp/data_lake_cache_abc/file.csv')",
            "path = '/tmp/results.pkl'",
        ],
    )
    def test_allowed_path_accepted(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is True

    def test_relative_path_accepted(self, server):
        ok, msg = server.validate_code("open('data.csv')")
        assert ok is True

    @pytest.mark.parametrize(
        "code",
        [
            "open('../../../../secret.txt')",
            "p = '../data/file.csv'",
            "pattern = '../../../../*'",
            "path = r'..\\..\\windows\\system32'",
        ],
    )
    def test_relative_parent_traversal_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "traversal" in msg.lower() or "not allowed" in msg.lower()

    def test_url_not_treated_as_path(self, server):
        """Double-slash URLs should not be flagged as paths."""
        ok, msg = server.validate_code("url = '//cdn.example.com/data.csv'")
        assert ok is True

    def test_bare_prefix_accepted(self, server):
        """The prefix itself (e.g. '/tmp') is allowed."""
        ok, msg = server.validate_code("path = '/tmp'")
        assert ok is True

    @pytest.mark.parametrize(
        "code",
        [
            "path = '/etc' + '/passwd'",
            "filename = 'passwd'\npath = f'/etc/{filename}'",
            "filename = 'passwd'\npath = '/etc/%s' % filename",
            "import os\npath = os.path.join('/etc', 'passwd')",
        ],
    )
    def test_dynamic_disallowed_path_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "outside the allowed directories" in msg.lower()

    @pytest.mark.parametrize(
        "code",
        [
            "filename = 'data.csv'\npath = f'/tmp/{filename}'",
            "filename = 'data.csv'\npath = '/tmp/%s' % filename",
            "import os\npath = os.path.join('/tmp', 'data.csv')",
        ],
    )
    def test_dynamic_allowed_path_accepted(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is True


class TestFStringSlashNotAbsolutePath:
    """An interior '/' between f-string placeholders is a display separator,
    not an absolute path.  Regression for the false positive where
    f"{done}/{total}" (and similar) was rejected as Absolute path '/'."""

    @pytest.mark.parametrize(
        "code",
        [
            'msg = f"coverage: {int(valid_xy.sum())}/{len(wa)}"',
            'msg = f"{done}/{total}"',
            'msg = f"rows {n}/{m} ok"',
            'label = f"{a}/{b}/{c}"',
            'ratio = f"{num}/{den}"',
            'padded = f"{value:/>5}"',
            # ".." that only appears because of an adjacent placeholder
            # (e.g. a numeric range) must likewise not trip traversal.
            'rng = f"{lo}..{hi}"',
        ],
    )
    def test_fstring_interior_slash_accepted(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is True, msg

    @pytest.mark.parametrize(
        "code",
        [
            # Genuine dynamic absolute paths must STILL be rejected: the
            # f-string, reconstructed as a whole, is rooted at '/'.
            'user = "x"\np = f"/etc/{user}/secrets"',
            'name = "x"\np = f"/{name}"',
            'p = f"/var/log/{name}.log"',
            # Nested f-string that resolves to an absolute path.
            "name = 'x'\np = f\"{f'/etc/{name}'}\"",
        ],
    )
    def test_fstring_genuine_absolute_path_still_rejected(self, server, code):
        ok, msg = server.validate_code(code)
        assert ok is False
        assert "outside the allowed directories" in msg.lower()

    def test_fstring_traversal_still_rejected(self, server):
        ok, msg = server.validate_code('base = "x"\np = f"{base}/../etc/passwd"')
        assert ok is False
        assert "traversal" in msg.lower() or "not allowed" in msg.lower()

    def test_fstring_allowed_prefix_accepted(self, server):
        ok, msg = server.validate_code('name = "x"\np = f"/tmp/{name}.csv"')
        assert ok is True, msg


# =====================================================================
# Integration: realistic multi-line code
# =====================================================================


class TestRealisticCode:
    def test_legitimate_data_analysis_accepted(self, server):
        code = """
import pandas as pd
import numpy as np

df = pd.read_csv('/tmp/grid_data.csv')
result = df.groupby('bus').agg({'p_mw': 'sum'})
result.to_csv('/tmp/aggregated.csv')
print(result)
"""
        ok, msg = server.validate_code(code)
        assert ok is True

    def test_filesystem_snooping_rejected(self, server):
        code = """
import os
for root, dirs, files in os.walk('/'):
    for f in files:
        print(os.path.join(root, f))
"""
        ok, msg = server.validate_code(code)
        assert ok is False

    def test_subprocess_shell_rejected(self, server):
        code = """
import subprocess
result = subprocess.run(['ls', '-la', '/'], capture_output=True, text=True)
print(result.stdout)
"""
        ok, msg = server.validate_code(code)
        assert ok is False

    def test_path_escape_attempt_rejected(self, server):
        code = """
from pathlib import Path
secret = Path('/etc/shadow').read_text()
print(secret)
"""
        ok, msg = server.validate_code(code)
        assert ok is False


# =====================================================================
# Subclass customisation
# =====================================================================


class TestSubclassCustomisation:
    @pytest.mark.parametrize("policy", ["_BLOCKED_FS_CALLS", "_BLOCKED_DANGEROUS_CALLS"])
    def test_regex_exception_does_not_override_explicit_prohibition(self, server, policy):
        setattr(server, policy, getattr(server, policy) | {"compile"})
        ok, message = server.validate_code("import re\nre.compile('example')")
        assert ok is False
        assert "not allowed" in message.lower()

    @pytest.mark.parametrize(
        "policy, name, code",
        [
            ("_BLOCKED_FS_CALLS", "open", "from pathlib import Path\nPath('file.txt').open()"),
            ("_BLOCKED_FS_CALLS", "open", "files.open('file.txt')"),
            ("_BLOCKED_FS_CALLS", "open", "f = files.open\nf('file.txt')"),
            ("_BLOCKED_FS_CALLS", "launch", "f = launch\nf(1)"),
            ("_BLOCKED_DANGEROUS_CALLS", "publish", "f = factory().publish\nf(1)"),
            ("_BLOCKED_DANGEROUS_CALLS", "walk", "f = walk\nf(1)"),
            ("_BLOCKED_DANGEROUS_CALLS", "glob", "from pathlib import Path\nPath('tmp').glob('*')"),
            ("_BLOCKED_DANGEROUS_CALLS", "replace", "import os\nos.linesep.replace('a', 'b')"),
        ],
    )
    def test_receiver_exemptions_do_not_override_configured_prohibitions(self, server, policy, name, code):
        assert server.validate_code(code) == (True, None)
        setattr(server, policy, getattr(server, policy) | {name})
        ok, message = server.validate_code(code)
        assert ok is False
        assert "not allowed" in message.lower()

    def test_custom_dangerous_call_not_exempted_by_alias_family(self, server):
        server._BLOCKED_DANGEROUS_CALLS = server._BLOCKED_DANGEROUS_CALLS | {"glob"}
        ok, msg = server.validate_code("from pathlib import Path\np = Path('/tmp')\nfind = p.glob\nfind('*.csv')")
        assert ok is False
        assert "not allowed" in msg.lower()

    def test_subclass_can_extend_blocked_calls(self):
        """Subclass can add more blocked calls."""

        class StricterServer(CodeExecutionServer):
            _BLOCKED_FS_CALLS = CodeExecutionServer._BLOCKED_FS_CALLS | {"open"}

        config = ServerConfig(name="strict", type="uv", description="Strict", dependency_file="# empty")
        strict = StricterServer(server_config=config, auth_config=create_noop_auth_config())

        ok, _ = strict.validate_code("open('/tmp/file.txt')")
        assert ok is False

    def test_subclass_can_add_allowed_prefixes(self):
        """Subclass can broaden allowed paths."""

        class PermissiveServer(CodeExecutionServer):
            _ALLOWED_PATH_PREFIXES = CodeExecutionServer._ALLOWED_PATH_PREFIXES + ("/mnt/data",)

        config = ServerConfig(name="permissive", type="uv", description="Permissive", dependency_file="# empty")
        permissive = PermissiveServer(server_config=config, auth_config=create_noop_auth_config())

        # /mnt/data is NOT allowed by default, but the subclass adds it
        ok, _ = permissive.validate_code("open('/mnt/data/shared/file.csv')")
        assert ok is True

        # Verify the base server still rejects /mnt/data
        base_config = ServerConfig(name="base", type="uv", description="Base", dependency_file="# empty")
        base = CodeExecutionServer(server_config=base_config, auth_config=create_noop_auth_config())
        ok, _ = base.validate_code("open('/mnt/data/shared/file.csv')")
        assert ok is False
