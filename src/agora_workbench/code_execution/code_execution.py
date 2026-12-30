"""Default code-execution behavior for ``CodeExecutionServer``."""

import ast
import asyncio
import io
import json
import logging
import os
import subprocess
import sys
from bisect import bisect_left
from collections import deque
from contextvars import ContextVar
from functools import lru_cache
from typing import Any, Awaitable, Callable, Iterable, Optional, TYPE_CHECKING

from fastapi import HTTPException
from fastmcp import Context

from . import agent_guidance
from .code_execution_models import CodeExecutionResult, ToolCallRecord
from .code_extraction import (
    ASSET_PATHLIB_IMPORT,
    _VAR_PREFIX_ASSET,
    build_asset_preamble,
    extract_references,
    generate_safe_varname,
    insert_asset_preamble,
    replace_literals_in_source,
)
from .sessions import get_current_session_id, get_current_user_identity, set_current_session
from .syntax_validation import parse_code

if TYPE_CHECKING:
    from . import CodeExecutionServer

LOGGER = logging.getLogger(__name__)

_MAX_AGENT_FAILED_TOOL_CALLS = 8
_VALIDATION_FUTURE_FLAGS: ContextVar[int] = ContextVar("validation_future_flags", default=0)


# Include platform-specific APIs even when they are unavailable on the host.
_OS_BLOCKED_PROCESS_CALLS: set[str] = {
    "_execvpe",
    "_spawnvef",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "fork",
    "forkpty",
    "popen",
    "posix_spawn",
    "posix_spawnp",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "startfile",
    "system",
}

_OS_BLOCKED_FS_CALLS: set[str] = {
    "listdir",
    "scandir",
    "walk",
    "fwalk",
    "getcwd",
    "chdir",
    "fchdir",
    "remove",
    "unlink",
    "rmdir",
    "removedirs",
    "rename",
    "renames",
    "replace",
    "link",
    "symlink",
    "readlink",
} | _OS_BLOCKED_PROCESS_CALLS

_GLOB_BLOCKED_FS_CALLS: set[str] = {"glob", "iglob"}
_PATHLIB_BLOCKED_FS_CALLS: set[str] = {"iterdir", "rglob"}

_BLOCKED_FS_CALLS: set[str] = _OS_BLOCKED_FS_CALLS | _GLOB_BLOCKED_FS_CALLS | _PATHLIB_BLOCKED_FS_CALLS

_FS_MODULE_FAMILIES: dict[str, str] = {
    "os": "os",
    "posix": "os",
    "nt": "os",
    "glob": "glob",
    "pathlib": "pathlib",
}

_BLOCKED_FS_CALLS_BY_FAMILY: dict[str, set[str]] = {
    "os": _OS_BLOCKED_FS_CALLS,
    "glob": _GLOB_BLOCKED_FS_CALLS,
    "pathlib": _PATHLIB_BLOCKED_FS_CALLS,
}

# Constructors whose return values belong to a dangerous module family.
# Used by _build_taint_set to trace e.g. ``p = Path(...)`` back to "pathlib".
_DANGEROUS_CONSTRUCTORS: dict[str, str] = {
    "Path": "pathlib",
    "PurePath": "pathlib",
    "PosixPath": "pathlib",
    "WindowsPath": "pathlib",
    "PurePosixPath": "pathlib",
    "PureWindowsPath": "pathlib",
}

# Known Path-returning methods, excluding methods that return strings or data.
_PATHLIB_PATH_RETURNING_CALLS: set[str] = {
    "absolute",
    "cwd",
    "expanduser",
    "from_uri",
    "home",
    "joinpath",
    "readlink",
    "relative_to",
    "rename",
    "replace",
    "resolve",
    "with_name",
    "with_segments",
    "with_stem",
    "with_suffix",
}


@lru_cache(maxsize=32)
def _read_kernel_wildcard_exports(python_executable: str) -> dict[str, set[str]] | None:
    """Probe trusted stdlib metadata once per configured interpreter, not the host."""
    source = """
import importlib, json
exports = {}
for name in ('os', 'posix', 'nt', 'glob', 'pathlib', 're'):
    try:
        module = importlib.import_module(name)
    except ImportError:
        exports[name] = []
        continue
    exports[name] = list(getattr(module, '__all__', [key for key in vars(module) if not key.startswith('_')]))
print(json.dumps(exports))
"""
    try:
        result = subprocess.run(
            [python_executable, "-I", "-S", "-B", "-c", source],
            capture_output=True,
            text=True,
            timeout=10,
            env={
                name: os.environ[name]
                for name in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH")
                if name in os.environ
            },
        )
        exports = json.loads(result.stdout) if result.returncode == 0 else None
        if isinstance(exports, dict) and all(
            isinstance(names, list) and all(isinstance(name, str) for name in names) for names in exports.values()
        ):
            return {module: set(names) for module, names in exports.items()}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        LOGGER.debug("Unable to read kernel wildcard exports; using conservative screening", exc_info=True)
    return None


def _kernel_wildcard_exports(server: "CodeExecutionServer") -> dict[str, set[str]]:
    configured = getattr(server, "_kernel_wildcard_exports", None)
    return configured if isinstance(configured, dict) else {}


_STDLIB_MODULE_REEXPORTS: dict[str, str] = {
    "glob.os": "os",
    "pathlib.os": "os",
}

_FS_DATA_SOURCES = {
    f"os.{name}"
    for name in (
        "altsep",
        "curdir",
        "defpath",
        "devnull",
        "environ",
        "environb",
        "extsep",
        "linesep",
        "name",
        "pardir",
        "pathsep",
        "sep",
    )
}

_DATA_SOURCES = _FS_DATA_SOURCES | {
    f"{module}.{member}"
    for module in set(_FS_MODULE_FAMILIES.values()) | {"builtins", "IPython"}
    for member in ("__name__", "__package__", "__doc__", "__file__", "__cached__")
}

_BUILTIN_DATA_TYPES = {
    f"builtins.{name}"
    for name in (
        "bool",
        "bytearray",
        "bytes",
        "complex",
        "dict",
        "float",
        "frozenset",
        "int",
        "list",
        "memoryview",
        "range",
        "set",
        "slice",
        "str",
        "tuple",
    )
}

_MAX_NAMESPACE_CONTAINER_DEPTH = 8
_MAX_PROVENANCE_SOURCES = 32
_MAPPING_ACCESSORS = {
    "get": ".__lookup__",
    "__getitem__": ".__lookup__",
    "keys": ".__keys__",
    "values": ".__values__",
    "items": ".__items__",
}
_CONTAINER_TAGS = ("[]", "{}", ".__key__", "[0]", "[1]")
_COMPLEX_SOURCE_SUFFIXES = (".__dict__", *_CONTAINER_TAGS, *_MAPPING_ACCESSORS.values())
_KERNEL_CONTROL_WILDCARDS = {"builtins.*", "IPython.*", "IPython.core.getipython.*"}
_IPYTHON_SUBMODULES = {"IPython.core", "IPython.core.getipython", "IPython.core.display", "IPython.display"}

# block calls and modules that can be used to directly circumvent the other blocks
_BLOCKED_KERNEL_ACCESSORS: set[str] = {"get_ipython"}

_BLOCKED_DANGEROUS_CALLS: set[str] = {
    "__import__",
    "eval",
    "exec",
    "compile",
    "getattr",
} | _BLOCKED_KERNEL_ACCESSORS

_BLOCKED_MODULES: set[str] = {
    "importlib",
    "_frozen_importlib",
    "_frozen_importlib_external",
    "_imp",
    "ctypes",
    "_ctypes",
    "subprocess",
    "shutil",
    "ftplib",
    "telnetlib",
    "smtplib",
    "http.server",
    "socketserver",
}

# Allowed absolute-path prefixes.  Paths outside these are rejected.
# /tmp covers the data-lake temp directories
_ALLOWED_PATH_PREFIXES: tuple[str, ...] = ("/tmp",)

_VALIDATION_DEPTH_ERROR = "Code is too deeply nested to validate. Simplify the expression and try again."
_VALIDATION_MEMORY_ERROR = "Code exceeds the validation memory budget. Simplify the code and try again."


def _saved_files_for_event(server: "CodeExecutionServer", session_id: str, artifacts: list[dict]) -> list[dict]:
    """Build saved-file metadata (name, mime, direct download URL) for the activity event.

    ``download_url`` points at the server's authenticated, owner-checked
    ``/artifacts`` endpoint. Composed the same way the GUI publisher
    builds reachable links (SERVER_PUBLIC_URL wins over the bind host/port).
    """
    public_base = (os.getenv("SERVER_PUBLIC_URL") or server.public_url()).rstrip("/")
    return [
        {
            "name": a["name"],
            "mime_type": a.get("mime_type"),
            "download_url": f"{public_base}/artifacts/{session_id}/{a['download_token']}/{a['name']}",
        }
        for a in artifacts
    ]


def _failed_tool_call_summary(tool_calls: list[ToolCallRecord | dict[str, Any]]) -> dict[str, Any]:
    """Return a bounded, argument-free summary of internal tool failures."""
    failures: list[dict[str, Any]] = []
    failure_count = 0
    summary_indexes: dict[tuple[str, str], int] = {}
    summary_truncated = False

    for call_index, raw_call in enumerate(tool_calls, start=1):
        call = raw_call if isinstance(raw_call, ToolCallRecord) else ToolCallRecord.model_validate(raw_call)
        domain_failure = call.result.get("success") is False
        if call.success and not domain_failure:
            continue

        failure_count += 1
        result_error = call.result.get("error")
        error = call.error or (result_error if isinstance(result_error, str) else None)
        if not error:
            error = "Tool returned success=false without an error message."
        # Raw errors distinguish failures but must not enter the agent payload.
        summary_key = (call.tool_name, error)

        existing_index = summary_indexes.get(summary_key)
        if existing_index is not None:
            failures[existing_index]["occurrences"] += 1
            continue
        if len(failures) >= _MAX_AGENT_FAILED_TOOL_CALLS:
            summary_truncated = True
            continue

        summary_indexes[summary_key] = len(failures)
        failures.append(
            {
                "first_call_index": call_index,
                "tool_name": call.tool_name,
                "error": "Tool call failed." if not call.success else "Tool returned success=false.",
                "occurrences": 1,
            }
        )

    if not failures:
        return {}
    return {
        "failed_tool_call_count": failure_count,
        "failed_tool_calls": failures,
        "failed_tool_calls_truncated": summary_truncated,
    }


def _agent_execution_payload(
    result: CodeExecutionResult | dict[str, Any],
    *,
    include_failed_tool_calls: bool = False,
) -> dict[str, Any]:
    """Return top-level execution data without complete internal tool traces."""
    if isinstance(result, CodeExecutionResult):
        payload = result.model_dump(exclude={"displays", "tool_calls"})
        tool_calls: list[ToolCallRecord | dict[str, Any]] = list(result.tool_calls)
    else:
        payload = dict(result)
        raw_tool_calls = payload.pop("tool_calls", [])
        tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []
    payload.pop("displays", None)
    if include_failed_tool_calls:
        payload.update(_failed_tool_call_summary(tool_calls))
    return payload


def _absolute_path_error(val: str, allowed_prefixes: "tuple[str, ...]") -> str:
    """Error for an absolute-path literal outside the allowed prefixes.

    The guard fires on any absolute-path-looking string literal regardless of
    intent (saving, loading, or a non-path string that merely starts with '/'),
    so the message covers all three actionable cases instead of presuming the
    model is saving a file:

    * save  -> ``AGORA_OUTPUT_DIR`` (the per-session output variable);
    * load  -> reference the data by its catalog/asset id, which auto-resolves
      to a local path;
    * scratch -> the listed prefixes, which are internal only (not visible to
      the user).
    """
    return (
        agent_guidance.redirect(
            f"Absolute path '{val}' is outside the allowed directories.",
            intents=[
                agent_guidance.SAVE_OUTPUT,
                agent_guidance.LOAD_ASSET,
                agent_guidance.SCRATCH_ONLY.format(prefixes=", ".join(allowed_prefixes)),
            ],
        )
        + "\nDo not hardcode any other absolute path."
    )


async def _run_validation(server: "CodeExecutionServer", validate: Callable, *args):
    """Snapshot kernel grammar without changing synchronous subclass hooks."""
    session_id = get_current_session_id()
    flags = 0
    if session_id is not None:
        try:
            flags = await server.session_manager.get_compiler_flags_for_session(session_id)
        except ValueError:
            raise
        except Exception as exc:
            LOGGER.warning("Unable to read kernel compiler state", exc_info=True)
            raise ValueError("Unable to read the execution kernel's compiler state.") from exc
    token = _VALIDATION_FUTURE_FLAGS.set(flags)
    try:
        return await asyncio.to_thread(validate, *args)
    finally:
        _VALIDATION_FUTURE_FLAGS.reset(token)


async def validate_code_async(server: "CodeExecutionServer", code: str) -> tuple[bool, Optional[str]]:
    try:
        return await _run_validation(server, server.validate_code, code)
    except ValueError as exc:
        return False, str(exc)


def _parse_code_for_validation(server: "CodeExecutionServer", code: str) -> ast.Module:
    if not code or not code.strip():
        raise ValueError("Code cannot be empty")
    try:
        return parse_code(code, server._python_executable, _VALIDATION_FUTURE_FLAGS.get())
    except SyntaxError as exc:
        raise ValueError(
            f"Code must be valid Python. SyntaxError: {exc}. IPython magics and shell escapes are not supported."
        ) from exc
    except RecursionError as exc:
        raise ValueError(_VALIDATION_DEPTH_ERROR) from exc
    except MemoryError as exc:
        raise ValueError(_VALIDATION_MEMORY_ERROR) from exc
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        LOGGER.warning("Code validation failed with the execution interpreter", exc_info=True)
        raise ValueError(
            "Unable to validate code with the execution interpreter. Contact the server operator."
        ) from exc


def validate_code(server: "CodeExecutionServer", code: str) -> tuple[bool, Optional[str]]:
    """
    Validate code before execution.

        This is best-effort screening of authorized agent-written Python,
        not a security sandbox for hostile code. Runtime filesystem access
        is governed by the kernel's OS permissions, not these source checks.

        Only Python that compiles with the configured execution interpreter
        is accepted. IPython magics and shell escapes are not supported.

        This implementation performs three layers of screening:

        1. **Blocked modules** – imports of modules listed in
           ``_BLOCKED_MODULES`` (including dynamic import and native-code
           loaders) and calls through known aliases are rejected outright.
        2. **Blocked function calls** – calls to filesystem-exploration,
           destructive, or process-launch functions listed in ``_BLOCKED_FS_CALLS``
           (e.g. ``os.listdir``, ``Path.iterdir``) are rejected.
           Unresolved bare filesystem names remain blocked unless a
           same-cell local helper is established in the relevant scope.
           Helpers defined in earlier cells cannot establish that exception.
           Namespace dictionary lookups retain callable provenance.
           Kernel control accessors cannot be passed as callable references.
        3. **Path restriction** – string literals that look like absolute
           paths (starting with ``/``) are checked against
           ``_ALLOWED_PATH_PREFIXES``.  References to paths outside
           those prefixes are rejected.

        Override in a subclass to relax, tighten, or replace these
        checks entirely.

        Returns:
            ``(True, None)`` when the code is acceptable, or
            ``(False, error_message)`` describing the violation.
    """
    try:
        return _validate_code(server, code)
    except RecursionError:
        return False, _VALIDATION_DEPTH_ERROR
    except MemoryError:
        return False, _VALIDATION_MEMORY_ERROR


def _validate_code(server: "CodeExecutionServer", code: str) -> tuple[bool, Optional[str]]:
    # --- AST-based analysis ---
    try:
        tree = _parse_code_for_validation(server, code)
    except ValueError as exc:
        return False, str(exc)

    blocked_calls = server._BLOCKED_FS_CALLS
    blocked_dangerous_calls = getattr(server, "_BLOCKED_DANGEROUS_CALLS", set())
    screened_calls = blocked_calls | blocked_dangerous_calls
    blocked_kernel_accessors = _BLOCKED_KERNEL_ACCESSORS & blocked_dangerous_calls
    blocked_modules = server._BLOCKED_MODULES
    allowed_prefixes = server._ALLOWED_PATH_PREFIXES
    wildcard_exports = _kernel_wildcard_exports(server)

    module_aliases: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".")[0]
                canonical = alias.name if alias.asname else local_name
                module_aliases.setdefault(local_name, set()).add(_canonical_fs_source(canonical))
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.split(".")[0]
            in (_FS_MODULE_FAMILIES.keys() | blocked_modules | {"re", "builtins", "IPython"})
        ):
            for alias in node.names:
                if alias.name == "*":
                    for name in wildcard_exports.get(node.module, screened_calls | set(_DANGEROUS_CONSTRUCTORS)):
                        module_aliases.setdefault(name, set()).add(_canonical_fs_source(f"{node.module}.{name}"))
                else:
                    canonical = _canonical_fs_source(f"{node.module}.{alias.name}")
                    module_aliases.setdefault(alias.asname or alias.name, set()).add(canonical)

    # Lightweight taint pass: trace variables back to dangerous sources
    tainted_vars = _build_taint_set(tree, module_aliases, screened_calls, blocked_dangerous_calls, blocked_modules)
    call_targets = {node: _call_target_leaves(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    regex_helper_targets = {
        id(target)
        for call in call_targets
        for target in _call_target_leaves(call.func, unwrap_call=False)
        if isinstance(target, ast.Name) and target.id == "agora_regex_compile"
    }
    local_helper_targets = _local_helper_target_ids(tree, call_targets, wildcard_exports)
    receiver_source_cache: dict[ast.AST, set[str]] = {}
    safe_receiver_types = _safe_receiver_types(tree, wildcard_exports)

    def resolve_sources(node: ast.AST) -> set[str]:
        return _resolve_receiver_sources(
            node, tainted_vars, receiver_source_cache, screened_calls, blocked_dangerous_calls
        )

    # Pre-collect "/" constant node IDs that are safely used as string-method
    # separators (e.g. s.split("/", 1) or "/".join(parts)).  These are not
    # filesystem paths and must not be rejected by the absolute-path check.
    str_delim_methods = frozenset(
        {"split", "rsplit", "partition", "rpartition", "join", "strip", "lstrip", "rstrip", "replace"}
    )
    safe_slash_ids: set[int] = set()
    # Pre-collect the literal fragments of f-strings.  An f-string such as
    # f"{done}/{total}" compiles to a JoinedStr whose ``.values`` hold the
    # interleaved literal Constants ("/") and FormattedValue placeholders.
    # ``ast.walk`` visits those inner Constants, but a fragment that merely
    # begins with "/" because a "/" follows a placeholder is NOT a filesystem
    # path literal — it is one piece of a display/format string.  These
    # fragments must be exempt from the per-literal absolute-path check; the
    # f-string is still validated as a whole via the JoinedStr branch below,
    # which reconstructs the full template (including placeholder positions)
    # and so still rejects genuine dynamic absolute paths like f"/etc/{x}".
    fstring_fragment_ids: set[int] = set()
    fstring_format_spec_ids: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            for part in n.values:
                if isinstance(part, ast.Constant):
                    fstring_fragment_ids.add(id(part))
        if isinstance(n, ast.FormattedValue) and n.format_spec is not None:
            fstring_format_spec_ids.add(id(n.format_spec))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            attr = n.func.attr
            if attr in str_delim_methods:
                # e.g. s.split("/", 1) — "/" is in args
                for arg in n.args:
                    if isinstance(arg, ast.Constant) and arg.value == "/":
                        safe_slash_ids.add(id(arg))
                # e.g. "/".join(parts) — "/" is the object the method is called on
                if isinstance(n.func.value, ast.Constant) and n.func.value.value == "/":
                    safe_slash_ids.add(id(n.func.value))

    static_strings: _StaticStringCache = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and node.id == "agora_regex_compile"
            and isinstance(node.ctx, ast.Load)
            and id(node) not in regex_helper_targets
        ):
            return False, "Call agora_regex_compile directly; it is a reserved intrinsic, not a first-class callable."
        if isinstance(node, ast.Name) and node.id == "agora_regex_compile" and not isinstance(node.ctx, ast.Load):
            return False, "agora_regex_compile is a reserved kernel helper and cannot be rebound."
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.arg))
            and (node.arg if isinstance(node, ast.arg) else node.name) == "agora_regex_compile"
            or isinstance(node, ast.alias)
            and (node.asname or node.name.split(".")[0]) == "agora_regex_compile"
        ):
            return False, "agora_regex_compile is a reserved kernel helper and cannot be rebound."
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "agora_regex_compile"
        ):
            return False, "agora_regex_compile is a callable-only reserved helper."
        if blocked_kernel_accessors and _references_kernel_control(
            node, tainted_vars, blocked_kernel_accessors, resolve_sources
        ):
            return False, agent_guidance.redirect(
                "Access to kernel control helpers and their namespaces is not allowed in submitted code. "
                "Use ordinary Python and the approved tools instead.",
                intents=[agent_guidance.DISCOVER_DATA, agent_guidance.LOAD_ASSET, agent_guidance.SAVE_OUTPUT],
            )

        # --- 1. Blocked imports ---
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                module_prefixes = [".".join(parts[:i]) for i in range(1, len(parts) + 1)]
                if any(prefix in blocked_modules for prefix in module_prefixes):
                    return False, agent_guidance.redirect(
                        f"Importing '{alias.name}' is not allowed in the code execution environment. "
                        f"Blocked modules: {', '.join(sorted(blocked_modules))}. You cannot shell out "
                        "or do direct filesystem/network I/O from the sandbox.",
                        intents=[
                            agent_guidance.DISCOVER_DATA,
                            agent_guidance.LOAD_ASSET,
                            agent_guidance.SAVE_OUTPUT,
                        ],
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                # Check both the root package and all dotted prefixes
                # so that e.g. "http.server" matches "from http.server import ...".
                parts = node.module.split(".")
                module_prefixes = [".".join(parts[:i]) for i in range(1, len(parts) + 1)]
                if any(prefix in blocked_modules for prefix in module_prefixes):
                    return False, agent_guidance.redirect(
                        f"Importing from '{node.module}' is not allowed in the code execution environment. "
                        f"Blocked modules: {', '.join(sorted(blocked_modules))}. You cannot shell out "
                        "or do direct filesystem/network I/O from the sandbox.",
                        intents=[
                            agent_guidance.DISCOVER_DATA,
                            agent_guidance.LOAD_ASSET,
                            agent_guidance.SAVE_OUTPUT,
                        ],
                    )

        # --- 2. Blocked function calls ---
        elif isinstance(node, ast.Call):
            for target in call_targets[node]:
                local_helper = id(target) in local_helper_targets
                if not local_helper and any(
                    source == module or source.startswith(module + ".")
                    for source in resolve_sources(target)
                    for module in blocked_modules
                ):
                    return False, agent_guidance.redirect(
                        "Calls through blocked modules are not allowed in the code execution environment. "
                        "Dynamic import and native-code loaders cannot bypass the execution policy.",
                        intents=[
                            agent_guidance.DISCOVER_DATA,
                            agent_guidance.LOAD_ASSET,
                            agent_guidance.SAVE_OUTPUT,
                        ],
                    )
                func_names = (
                    {target.id}
                    if local_helper and isinstance(target, ast.Name)
                    else _resolve_call_names(
                        target, tainted_vars, receiver_source_cache, screened_calls, blocked_dangerous_calls
                    )
                )
                if isinstance(target, ast.Name):
                    bare_name = target.id
                    # Alias information cannot erase the original bare-name restriction.
                    if bare_name in blocked_dangerous_calls or bare_name in blocked_calls:
                        func_names.add(bare_name)
                    if local_helper:
                        func_names -= _BLOCKED_FS_CALLS - blocked_dangerous_calls
                for func_name in sorted(func_names & screened_calls):
                    # Receiver exemptions never override custom or explicitly dangerous rules.
                    if (
                        func_name in _BLOCKED_FS_CALLS
                        and func_name not in blocked_dangerous_calls
                        and _is_safe_imported_module_call(target, func_name, safe_receiver_types)
                    ):
                        continue
                    return False, agent_guidance.redirect(
                        f"Call to '{func_name}' is not allowed. "
                        + (
                            "Use agora_regex_compile(pattern, flags=0) for regex compilation. "
                            if func_name == "compile"
                            else ""
                        )
                        + "Filesystem exploration/manipulation, "
                        "process creation/execution, and dangerous metaprogramming functions are blocked "
                        "in the code execution environment.",
                        intents=[
                            agent_guidance.DISCOVER_DATA,
                            agent_guidance.LOAD_ASSET,
                            agent_guidance.SAVE_OUTPUT,
                        ],
                    )

        # --- 3. Absolute-path restriction ---
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # f-string literal fragments are validated holistically by the
            # JoinedStr branch below (which reconstructs the full template),
            # not as standalone path literals.  Skip them here so that a
            # fragment beginning with "/" or containing ".." solely because
            # of an adjacent placeholder — e.g. the "/" in f"{done}/{total}"
            # — is not misread as an absolute path or traversal.
            if id(node) in fstring_fragment_ids:
                continue

            val = node.value.strip()
            if _contains_parent_traversal(val):
                return False, agent_guidance.redirect(
                    "Relative path traversal using '..' is not allowed in the code execution environment.",
                    intents=[agent_guidance.LOAD_ASSET, agent_guidance.SAVE_OUTPUT],
                )

            # Skip '/' only when it is a safe string-method delimiter
            # (e.g. s.split("/", 1)).  All other absolute paths are checked.
            if val.startswith("/") and not val.startswith("//") and id(node) not in safe_slash_ids:
                # Looks like an absolute POSIX path; check prefixes.
                if not any(val == prefix or val.startswith(prefix + "/") for prefix in allowed_prefixes):
                    return False, _absolute_path_error(val, allowed_prefixes)

        elif isinstance(node, (ast.BinOp, ast.JoinedStr, ast.Call)):
            # A format specification such as the "/>5" in f"{value:/>5}"
            # controls presentation; it is not a standalone path expression.
            if id(node) in fstring_format_spec_ids:
                continue
            for candidate in _extract_dynamic_path_candidates(node, module_aliases, static_strings):
                val = candidate.strip()
                if _contains_parent_traversal(val):
                    return False, agent_guidance.redirect(
                        "Relative path traversal using '..' is not allowed in the code execution environment.",
                        intents=[agent_guidance.LOAD_ASSET, agent_guidance.SAVE_OUTPUT],
                    )

                if val.startswith("/") and not val.startswith("//"):
                    if not any(val == prefix or val.startswith(prefix + "/") for prefix in allowed_prefixes):
                        return False, _absolute_path_error(val, allowed_prefixes)

    return True, None


def _references_kernel_control(
    node: ast.AST,
    tainted_vars: dict[str, set[str]],
    accessors: set[str],
    resolve_sources: Callable[[ast.AST], set[str]],
) -> bool:
    """Reject callable references and namespaces exposing the kernel control accessor."""
    names: set[str] = set()
    sources: set[str] = set()
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        names.add(node.id)
        sources = tainted_vars.get(node.id, set())
    elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        names.add(node.attr)
        if node.attr == "__dict__":
            sources = resolve_sources(node)
    elif isinstance(node, ast.alias):
        names.add(node.name.rsplit(".", 1)[-1])
        sources = tainted_vars.get(node.asname or node.name.split(".")[0], set())
    elif isinstance(node, (ast.Call, ast.Subscript)):
        sources = resolve_sources(node)
    return bool(names & accessors) or any(_is_kernel_control_source(source, accessors) for source in sources)


def _is_kernel_control_source(source: str, accessors: set[str]) -> bool:
    """Retain reference restrictions when a restricted source is held in a container."""
    while marker := next((tag for tag in _CONTAINER_TAGS if source.endswith(tag)), None):
        source = source[: -len(marker)]
    return (
        source.rsplit(".", 1)[-1] in accessors
        or source in {"builtins.__dict__", "IPython.__dict__"}
        or source in _KERNEL_CONTROL_WILDCARDS
    )


def _unwrap_callable(func: ast.expr) -> ast.expr:
    """Treat explicit callable wrappers like the underlying call target."""
    while isinstance(func, ast.Attribute) and func.attr == "__call__":
        func = func.value
    return func


def _resolve_call_names(
    func: ast.expr,
    tainted_vars: dict[str, set[str]],
    receiver_source_cache: dict[ast.AST, set[str]],
    screened_calls: set[str],
    dangerous_calls: set[str],
) -> set[str]:
    """Resolve callable provenance; apply receiver exemptions separately for each target."""
    func = _unwrap_callable(func)
    if isinstance(func, ast.Attribute):
        return {func.attr}
    sources = (
        tainted_vars.get(func.id)
        if isinstance(func, ast.Name)
        else _resolve_receiver_sources(func, tainted_vars, receiver_source_cache, screened_calls, dangerous_calls)
    )
    if not sources:
        return {func.id} if isinstance(func, ast.Name) else set()
    names = set()
    for source in sources:
        family = source.split(".")[0]
        name = source.rsplit(".", 1)[-1]
        if name == "*":
            names.update(_BLOCKED_FS_CALLS_BY_FAMILY.get(family, set()))
            if family == "builtins":
                names.update(dangerous_calls)
            elif family == "IPython":
                names.update(_BLOCKED_KERNEL_ACCESSORS & dangerous_calls)
        else:
            names.add(name)
    return names


def _call_target_leaves(func: ast.expr, *, unwrap_call: bool = True) -> list[ast.expr]:
    """List possible direct targets without following conditions or evaluated code."""
    pending = [func]
    targets = []
    while pending:
        target = pending.pop()
        if unwrap_call:
            target = _unwrap_callable(target)
        if isinstance(target, ast.IfExp):
            pending.extend((target.orelse, target.body))
        elif isinstance(target, ast.BoolOp):
            pending.extend(reversed(target.values))
        elif isinstance(target, ast.NamedExpr):
            pending.append(target.value)
        else:
            targets.append(target)
    return targets


def _scope_resolver(tree: ast.Module, nodes: list[ast.AST]):
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    suites: dict[ast.AST, tuple[ast.AST, str]] = {
        statement: (node, field)
        for node in nodes
        for field, value in ast.iter_fields(node)
        if isinstance(value, list)
        for statement in value
        if isinstance(statement, ast.stmt)
    }
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    comprehensions = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    scopes: dict[ast.AST, ast.AST] = {}
    loop_ancestors: dict[ast.AST, frozenset[ast.AST]] = {}
    pending: list[tuple[ast.AST, ast.AST, frozenset[ast.AST]]] = [(tree, tree, frozenset())]
    while pending:
        node, scope, active_loops = pending.pop()
        scopes[node] = scope
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loop_ancestors[node] = active_loops
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.comprehension)):
            active_loops = active_loops | {node}
        for child in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(node, (*functions, ast.ClassDef)) and suites.get(child) == (node, "body"):
                child_scope = node
            elif isinstance(node, ast.Lambda) and child is node.body:
                child_scope = node
            elif isinstance(node, comprehensions):
                child_scope = node
            elif isinstance(node, ast.comprehension):
                container = parents[node]
                if child is node.iter and node is container.generators[0]:
                    child_scope = scopes[container]
            elif isinstance(node, ast.NamedExpr) and child is node.target:
                while isinstance(child_scope, comprehensions):
                    child_scope = scopes[child_scope]
            pending.append((child, child_scope, active_loops))

    def enclosing_scope(node: ast.AST) -> ast.AST:
        return scopes.get(node, tree)

    return parents, suites, enclosing_scope, loop_ancestors


def _safe_receiver_types(tree: ast.Module, wildcard_exports: dict[str, set[str]]) -> dict[ast.AST, frozenset[str]]:
    """Prove lexical, preceding values without collapsing possible receiver families."""
    nodes = list(ast.walk(tree))
    parents, suites, enclosing_scope, loop_ancestors = _scope_resolver(tree, nodes)
    bindings: dict[tuple[ast.AST, str], list[tuple[tuple[int, int], ast.expr | str | None]]] = {}
    wildcards: dict[ast.AST, dict[str | None, list[tuple[int, int]]]] = {}
    declared: dict[tuple[ast.AST, str], bool] = {}
    repeated: dict[tuple[ast.AST, str], set[ast.AST]] = {}
    attribute_writes: list[ast.Attribute] = []
    known_targets: dict[ast.Name, tuple[ast.expr, ast.stmt]] = {}
    for node in nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            declared.update({(enclosing_scope(node), name): isinstance(node, ast.Global) for name in node.names})
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            scope = enclosing_scope(node)
            if suites.get(node) == (scope, "body"):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                unpacking = [(target, node.value) for target in targets]
                while unpacking:
                    target, value = unpacking.pop()
                    if isinstance(target, ast.Name):
                        known_targets[target] = (value, node)
                    elif (
                        isinstance(target, (ast.Tuple, ast.List))
                        and isinstance(value, (ast.Tuple, ast.List))
                        and len(target.elts) == len(value.elts)
                        and not any(isinstance(item, ast.Starred) for item in (*target.elts, *value.elts))
                    ):
                        unpacking.extend(zip(target.elts, value.elts))

    def position(node: ast.AST, end: bool = False) -> tuple[int, int]:
        if isinstance(node, ast.comprehension):
            node = parents[node]
        return (
            (getattr(node, "end_lineno", None) if end else None) or node.lineno,
            (getattr(node, "end_col_offset", None) if end else None) or node.col_offset,
        )

    def bind(scope, name, node, value=None, anchor=None):
        bindings.setdefault((scope, name), []).append((position(anchor or node, end=anchor is not None), value))
        current = node
        while current in parents and current is not scope:
            if isinstance(current, (ast.For, ast.AsyncFor, ast.While, ast.comprehension)):
                repeated.setdefault((scope, name), set()).add(current)
            current = parents[current]

    for node in nodes:
        scope = enclosing_scope(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            value, anchor = known_targets.get(node, (None, None))
            bind(scope, node.id, node, value, anchor)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            attribute_writes.append(node)
        elif isinstance(node, ast.arg):
            owner = parents[parents[node]]
            bindings.setdefault((owner, node.arg), []).append(((0, 0), None))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(scope, node.name, node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            unconditional = suites.get(node) == (scope, "body")
            for alias in node.names:
                if alias.name == "*":
                    module = (
                        node.module if unconditional and node.level == 0 and node.module in wildcard_exports else None
                    )
                    anchor = node
                    current = node
                    while current in parents and current is not scope:
                        if isinstance(current, (ast.For, ast.AsyncFor, ast.While)):
                            anchor = current
                        current = parents[current]
                    wildcards.setdefault(scope, {}).setdefault(module, []).append(position(anchor, end=anchor is node))
                    continue
                if isinstance(node, ast.Import):
                    name = alias.asname or alias.name.split(".")[0]
                    source = "module:" + _canonical_fs_source(alias.name if alias.asname else name)
                else:
                    name = alias.asname or alias.name
                    source = "from:" + _canonical_fs_source(f"{node.module}.{alias.name}")
                absolute = isinstance(node, ast.Import) or node.level == 0
                bind(scope, name, node, source if unconditional and absolute else None, node)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bind(scope, node.name, node)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bind(scope, node.rest, node)
    for events in bindings.values():
        events.sort(key=lambda event: event[0])
    for modules in wildcards.values():
        for positions in modules.values():
            positions.sort()

    def declared_owner(scope, name):
        target_scope = tree if declared[(scope, name)] else enclosing_scope(scope)
        while target_scope is not tree and (
            isinstance(target_scope, ast.ClassDef) or (target_scope, name) not in bindings
        ):
            target_scope = enclosing_scope(target_scope)
        return target_scope

    external_writes = set()
    for scope, name in declared:
        if scope is tree or (scope, name) not in bindings:
            continue
        external_writes.add((declared_owner(scope, name), name))
    binding_positions = {key: [event[0] for event in events] for key, events in bindings.items()}
    import_run_starts = {}
    for key, events in bindings.items():
        starts = []
        start = 0
        previous = None
        for index, (_, value) in enumerate(events):
            if not isinstance(value, str) or value != previous:
                start = index
            starts.append(start)
            previous = value
        import_run_starts[key] = starts
    name_values: dict[ast.Name, ast.expr] = {}
    import_sources: dict[ast.Name, str] = {}
    reference_info = {}
    deferred_scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)
    for node in nodes:
        if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        scope = enclosing_scope(node)
        before = position(node)
        deferred = False
        ancestors = loop_ancestors[node]
        while True:
            key = (scope, node.id)
            if key in declared and scope is not tree:
                before = min(before, position(scope))
                deferred = True
                scope = declared_owner(scope, node.id)
                continue
            if key in external_writes:
                break
            events = bindings.get(key, [])
            locations = binding_positions.get(key, [])
            index = bisect_left(locations, before)
            candidate = events[index - 1] if index else None
            changed_later = deferred and index < len(events)
            latest_wildcard = (0, 0)
            for module, positions in wildcards.get(scope, {}).items():
                if module is not None and node.id not in wildcard_exports[module]:
                    continue
                count = bisect_left(positions, before)
                if count:
                    latest_wildcard = max(latest_wildcard, positions[count - 1])
                changed_later |= deferred and count < len(positions)
                if count and (candidate is None or positions[count - 1] > candidate[0]):
                    candidate = (positions[count - 1], "from:" + module + "." + node.id if module else None)
            if repeated.get(key, set()) & ancestors or changed_later:
                break
            if candidate is not None:
                value = candidate[1]
                # Conflicting references keep their conservative provenance;
                # an explicit builtin value can establish a fresh data proof.
                references = index - bisect_left(locations, latest_wildcard)
                if references > 1 and not isinstance(
                    value, (ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.JoinedStr)
                ):
                    if not isinstance(value, str) or import_run_starts[key][index - 1] > index - references:
                        break
                if isinstance(value, ast.expr):
                    name_values[node] = value
                elif isinstance(value, str):
                    import_sources[node] = value
                reference_info[node] = (key, candidate[0], deferred)
                break
            if events or scope is tree:
                break
            if isinstance(scope, deferred_scopes):
                before = position(scope)
                deferred = True
            scope = enclosing_scope(scope)
            while isinstance(scope, ast.ClassDef):
                scope = enclosing_scope(scope)

    group_parents = {}
    group_ranks = {}

    def group(key):
        group_parents.setdefault(key, key)
        current = key
        while group_parents[current] != current:
            current = group_parents[current]
        while key != current:
            previous = group_parents[key]
            group_parents[key] = current
            key = previous
        return current

    def join(left, right):
        left, right = group(left), group(right)
        if left == right:
            return
        if group_ranks.get(left, 0) < group_ranks.get(right, 0):
            left, right = right, left
        group_parents[right] = left
        if group_ranks.get(left, 0) == group_ranks.get(right, 0):
            group_ranks[left] = group_ranks.get(left, 0) + 1

    def binding_owner(node):
        scope, name = enclosing_scope(node), node.id
        while scope is not tree:
            if (scope, name) in declared:
                scope = declared_owner(scope, name)
            elif (scope, name) in bindings:
                break
            else:
                scope = enclosing_scope(scope)
                while isinstance(scope, ast.ClassDef):
                    scope = enclosing_scope(scope)
        return scope, name

    module_groups = {}
    mutations = {}
    unknown_mutations = []
    all_mutations = []
    if attribute_writes:
        uncertain = set()
        module_imports = set()
        for key, events in bindings.items():
            group(key)
            for _, value in events:
                if isinstance(value, ast.Name):
                    join(key, binding_owner(value))
                elif isinstance(value, str):
                    imported = ("import", value)
                    join(key, imported)
                    if value.startswith("module:"):
                        module_imports.add(imported)
                    else:
                        uncertain.add(key)
                else:
                    uncertain.add(key)
        uncertain = {group(key) for key in uncertain}
        for imported in module_imports:
            root = group(imported)
            module_groups.setdefault(root, set()).add(imported[1])
        module_groups = {
            root: sources for root, sources in module_groups.items() if len(sources) == 1 and root not in uncertain
        }
        # Imports and simple assignments share identity, not merely a receiver kind.
        # Other write targets can alias any previously established object.
        for node in attribute_writes:
            anchor = node
            while anchor in parents and not isinstance(anchor, ast.stmt):
                anchor = parents[anchor]
            when = position(anchor, end=isinstance(anchor, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)))
            current = node
            while current in parents:
                current = parents[current]
                if isinstance(current, (*deferred_scopes, ast.For, ast.AsyncFor, ast.While, ast.comprehension)):
                    when = min(when, position(current))
            root = group(binding_owner(node.value)) if isinstance(node.value, ast.Name) else None
            if root in module_groups:
                mutations.setdefault(root, []).append(when)
            else:
                unknown_mutations.append(when)
            all_mutations.append(when)
        for positions in (*mutations.values(), unknown_mutations, all_mutations):
            positions.sort()

    @lru_cache(maxsize=None)
    def in_deferred_scope(scope):
        return scope is not tree and (isinstance(scope, deferred_scopes) or in_deferred_scope(enclosing_scope(scope)))

    def invalidated(node, kinds, origin):
        key, snapshot, captured = reference_info[node]
        root = group(key)
        deferred = in_deferred_scope(enclosing_scope(node))
        before = (float("inf"), 0) if captured or (origin == (0, 0) and deferred) else position(node)
        positions = [unknown_mutations]
        if any(kind == "module" or kind.startswith("module:") for kind in kinds):
            positions.append(mutations.get(root, []) if root in module_groups else all_mutations)
        if any(bisect_left(points, before) > bisect_left(points, origin) for points in positions):
            return True
        source = import_sources.get(node, "")
        if source.startswith("from:"):
            parent = ("import", "module:" + source[5:].rsplit(".", 1)[0])
            points = mutations.get(group(parent), [])
            if bisect_left(points, (float("inf"), 0) if deferred else snapshot):
                return True
        return False

    # Include stable earlier bindings in the dependency DAG, resolving every
    # expression once rather than repeatedly rescanning alias chains.
    pending: list[tuple[ast.AST, bool]] = [(tree, False)]
    visited: set[ast.AST] = set()
    active: set[ast.AST] = set()
    cyclic: set[ast.AST] = set()
    ordered: list[ast.AST] = []
    while pending:
        node, ready = pending.pop()
        if node in visited:
            continue
        if not ready and node in active:
            cyclic.add(node)
            continue
        if ready:
            active.remove(node)
            visited.add(node)
            ordered.append(node)
        else:
            active.add(node)
            pending.append((node, True))
            pending.extend((child, False) for child in ast.iter_child_nodes(node))
            if isinstance(node, ast.Name) and node in name_values:
                pending.append((name_values[node], False))
    safe: dict[ast.AST, frozenset[str]] = {}
    origins = {}
    string_results = {
        "replace",
        "strip",
        "lstrip",
        "rstrip",
        "lower",
        "upper",
        "casefold",
        "capitalize",
        "title",
        "swapcase",
        "join",
        "format",
        "format_map",
        "removeprefix",
        "removesuffix",
        "center",
        "ljust",
        "rjust",
        "zfill",
    }
    for node in ordered:
        if node in cyclic:
            continue
        kinds: set[str] = set()
        origin = None
        if isinstance(node, ast.Constant):
            kinds.add(type(node.value).__name__)
        elif isinstance(node, (ast.List, ast.ListComp)):
            kinds.add("list")
        elif isinstance(node, ast.Tuple):
            kinds.add("tuple")
        elif isinstance(node, (ast.Set, ast.SetComp)):
            kinds.add("set")
        elif isinstance(node, (ast.Dict, ast.DictComp)):
            kinds.add("dict")
        elif isinstance(node, ast.JoinedStr):
            kinds.add("str")
        elif isinstance(node, ast.Name):
            if node in name_values and name_values[node] in safe:
                kinds.update(safe[name_values[node]])
                origin = origins[name_values[node]]
            elif node in import_sources:
                origin = (0, 0)
                mode, source = import_sources[node].split(":", 1)
                if source in _FS_DATA_SOURCES:
                    kinds.add("str")
                elif source.startswith("pathlib.") and source.rsplit(".", 1)[-1] in _DANGEROUS_CONSTRUCTORS:
                    kinds.add("constructor:pathlib")
                elif source in _FS_MODULE_FAMILIES:
                    kinds.add("module:" + source)
                elif mode == "module" and source.split(".")[0] not in _FS_MODULE_FAMILIES:
                    kinds.add("module")
        elif isinstance(node, ast.NamedExpr) and node.value in safe:
            kinds.update(safe[node.value])
            origin = origins[node.value]
        elif isinstance(node, (ast.IfExp, ast.BoolOp)):
            values = [node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values
            if all(value in safe for value in values):
                kinds.update(kind for value in values for kind in safe[value])
                origin = min(origins[value] for value in values)
        elif isinstance(node, ast.Attribute):
            for kind in safe.get(node.value, ()):
                if kind == "module:os" and f"os.{node.attr}" in _FS_DATA_SOURCES:
                    kinds.add("str")
                elif kind == "module:pathlib" and node.attr in _DANGEROUS_CONSTRUCTORS:
                    kinds.add("constructor:pathlib")
                elif kind == "pathlib" and node.attr in {"parent", "parents"}:
                    kinds.add("pathlib" if node.attr == "parent" else "pathlib_parents")
                elif kind == "pathlib" and node.attr in {"name", "stem", "suffix", "drive", "root", "anchor"}:
                    kinds.add("str")
                elif kind == "pathlib" and node.attr in {"parts", "suffixes"}:
                    kinds.add("tuple" if node.attr == "parts" else "list")
                elif kind in {"pathlib", "constructor:pathlib"} and node.attr in _PATHLIB_PATH_RETURNING_CALLS:
                    kinds.add("factory:pathlib")
                elif node.attr in _BLOCKED_FS_CALLS and not kind.startswith(("method:", "factory:")):
                    kinds.add("method:" + kind)
                else:
                    kinds.clear()
                    break
        elif isinstance(node, ast.Subscript) and safe.get(node.value) == {"pathlib_parents"}:
            kinds.add("pathlib")
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = safe.get(node.left, frozenset()), safe.get(node.right, frozenset())
            if (
                left
                and right
                and (left | right) <= {"pathlib", "str"}
                and (left == {"pathlib"} or right == {"pathlib"})
            ):
                kinds.add("pathlib")
        elif (
            isinstance(node, ast.Call)
            and safe.get(node.func)
            and safe[node.func] <= {"constructor:pathlib", "factory:pathlib"}
        ):
            kinds.add("pathlib")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            for kind in safe.get(node.func.value, ()):
                if kind in {"str", "bytes"} and node.func.attr in string_results:
                    kinds.add(kind)
                elif kind in {"str", "bytes"} and node.func.attr in {"split", "rsplit", "splitlines"}:
                    kinds.add("list")
                elif kind in {"list", "dict", "set"} and node.func.attr == "copy":
                    kinds.add(kind)
                elif kind == "pathlib" and node.func.attr in {"read_text", "read_bytes"}:
                    kinds.add("str" if node.func.attr == "read_text" else "bytes")
                else:
                    kinds.clear()
                    break
        if kinds:
            origin = origin or position(node)
            if attribute_writes and isinstance(node, ast.Name) and invalidated(node, kinds, origin):
                continue
            safe[node] = frozenset(kinds)
            origins[node] = origin
    return safe


def _local_helper_target_ids(
    tree: ast.Module,
    call_targets: dict[ast.Call, list[ast.expr]] | None = None,
    wildcard_exports: dict[str, set[str]] | None = None,
) -> set[int]:
    """Prove stable, preceding helpers; wildcard overrides require module-body definitions."""
    nodes = list(ast.walk(tree))
    if call_targets is None:
        call_targets = {node: _call_target_leaves(node.func) for node in nodes if isinstance(node, ast.Call)}
    named_targets = [
        (node, target) for node, targets in call_targets.items() for target in targets if isinstance(target, ast.Name)
    ]
    parents, suites, enclosing_scope, _ = _scope_resolver(tree, nodes)
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    call_names = {target.id for _, target in named_targets}

    def local_lambdas(value: ast.expr) -> set[ast.Lambda] | None:
        if isinstance(value, ast.Lambda):
            return {value}
        if isinstance(value, ast.IfExp):
            values = [value.body, value.orelse]
        elif isinstance(value, ast.BoolOp):
            values = value.values
        else:
            return None
        helpers: set[ast.Lambda] = set()
        for item in values:
            group = local_lambdas(item)
            if group is None:
                return None
            helpers.update(group)
        return helpers

    bindings: dict[ast.AST, dict[str, list[ast.stmt | None]]] = {}
    wildcard_imports: set[ast.stmt] = set()
    safe_targets: dict[ast.Name, ast.stmt] = {}
    recursive_lambdas: dict[tuple[ast.stmt, str], set[ast.Lambda]] = {}
    forbidden: set[str] = set()

    def bind(scope: ast.AST, name: str, definition: ast.stmt | None = None) -> None:
        if name in call_names:
            bindings.setdefault(scope, {}).setdefault(name, []).append(definition)

    for node in nodes:
        scope = enclosing_scope(node)
        if isinstance(node, functions):
            definition = node if not node.decorator_list else None
            bind(scope, node.name, definition)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    groups_by_name: dict[str, list[set[ast.Lambda] | None]] = {}
                    for name, value in _assignment_bindings(target, node.value):
                        if name in call_names:
                            groups_by_name.setdefault(name, []).append(local_lambdas(value))
                    helper_names = set()
                    for name, groups in groups_by_name.items():
                        if all(group is not None for group in groups):
                            helper_names.add(name)
                            recursive_lambdas.setdefault((node, name), set()).update(
                                helper for group in groups if group is not None for helper in group
                            )
                    for name in _assignment_target_names(target):
                        if name.id in helper_names:
                            safe_targets[name] = node
        elif isinstance(node, ast.ClassDef):
            bind(scope, node.name)
        elif isinstance(node, ast.arg):
            bind(parents[parents[node]], node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    module = node.module if isinstance(node, ast.ImportFrom) and node.level == 0 else ""
                    names = (wildcard_exports or {}).get(module or "", call_names)
                    wildcard_imports.add(node)
                    for name in names:
                        bind(scope, name, node)
                else:
                    bind(scope, alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            forbidden.update(node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bind(scope, node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bind(scope, node.rest)
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bind(enclosing_scope(node), node.id, safe_targets.get(node))

    helper_definitions: dict[tuple[ast.AST, str], set[ast.stmt]] = {}
    earliest: dict[tuple[ast.AST, str], dict[tuple[ast.AST, str], tuple[int, int]]] = {}
    for scope, names in bindings.items():
        for name, definitions in names.items():
            if any(definition is None for definition in definitions):
                continue
            key = (scope, name)
            statements = {definition for definition in definitions if definition is not None}
            imports = statements & wildcard_imports
            statements -= wildcard_imports
            if imports:
                # A repeating suite cannot establish a stable wildcard override.
                module_suite = (tree, "body")
                if any(suites[statement] != module_suite for statement in imports):
                    continue
                latest_import = max((statement.lineno, statement.col_offset) for statement in imports)
                statements = {
                    statement for statement in statements if latest_import < (statement.lineno, statement.col_offset)
                }
                if not any(suites[statement] == module_suite for statement in statements):
                    continue
            if not statements:
                continue
            helper_definitions[key] = statements
            positions = earliest[key] = {}
            for definition in statements:
                suite = suites[definition]
                position = (definition.lineno, definition.col_offset)
                positions[suite] = min(positions.get(suite, position), position)

    allowed: set[int] = set()
    for node, target in named_targets:
        name = target.id
        if name in forbidden:
            continue
        scope = enclosing_scope(node)
        seen: set[ast.AST] = set()
        while True:
            seen.add(scope)
            definitions = bindings.get(scope, {}).get(name)
            if definitions is not None:
                key = (scope, name)
                if key in helper_definitions:
                    anchor = node
                    while anchor in parents:
                        if isinstance(anchor, ast.stmt):
                            position = earliest[key].get(suites[anchor])
                            preceding = position is not None and position < (anchor.lineno, anchor.col_offset)
                            recursive = anchor in helper_definitions[key] and (
                                anchor in seen or bool(recursive_lambdas.get((anchor, name), set()) & seen)
                            )
                            if preceding or recursive:
                                allowed.add(id(target))
                                break
                        anchor = parents[anchor]
                break
            if scope is tree:
                break
            scope = enclosing_scope(scope)
            while isinstance(scope, ast.ClassDef):
                scope = enclosing_scope(scope)
    return allowed


def _contains_parent_traversal(path_literal: str) -> bool:
    """Return True when a string literal contains parent-directory traversal segments."""
    if not path_literal:
        return False
    # Ignore URL-like strings; traversal rules are for filesystem paths.
    if "://" in path_literal or path_literal.startswith("//"):
        return False

    normalized = path_literal.replace("\\", "/")
    return ".." in normalized.split("/")


def _is_safe_imported_module_call(
    target: ast.expr,
    func_name: Optional[str],
    safe_receiver_types: dict[ast.AST, frozenset[str]],
) -> bool:
    """Exempt only known unrelated families or explicitly proven safe results."""
    if not func_name:
        return False
    if isinstance(target, ast.Name):
        kinds = safe_receiver_types.get(target, frozenset())
        if target.id == func_name or not kinds or not all(kind.startswith(("method:", "factory:")) for kind in kinds):
            return False
        kinds = frozenset(kind.split(":", 1)[-1] for kind in kinds)
    elif isinstance(target, ast.Attribute):
        kinds = safe_receiver_types.get(target.value, frozenset())
    else:
        return False
    return bool(kinds) and all(
        not kind.startswith(("method:", "factory:"))
        and func_name not in _BLOCKED_FS_CALLS_BY_FAMILY.get(kind.rsplit(":", 1)[-1], set())
        for kind in kinds
    )


class _IterationElement(ast.expr):
    """Analysis-only expression for an iterable's element rather than an indexed value."""

    _fields = ("value", "index")
    value: ast.expr
    index: int | slice | None = None


def _build_taint_set(
    tree: ast.AST,
    module_aliases: dict[str, set[str]],
    screened_calls: set[str],
    dangerous_calls: set[str],
    blocked_modules: set[str],
) -> dict[str, set[str]]:
    """Retain restricted module/member sources across imports and local bindings."""
    dangerous_families = {"os", "glob", "pathlib", "re", "builtins", "IPython"} | {
        module for module in blocked_modules if "." not in module
    }
    tainted = {
        local_name: {canonical for canonical in sources if canonical.split(".")[0] in dangerous_families}
        for local_name, sources in module_aliases.items()
    }
    # Only exclusively non-system imports suppress implicit module assumptions.
    implicit_modules = _FS_MODULE_FAMILIES | {family: family for family in dangerous_families}
    for name, family in implicit_modules.items():
        if name not in module_aliases or tainted.get(name):
            tainted.setdefault(name, set()).add(family)
    for name in _BLOCKED_DANGEROUS_CALLS | {"vars"}:
        if name not in module_aliases:
            tainted.setdefault(name, set()).add(f"builtins.{name}")
    # Python supplies this module/dict namespace without an explicit import.
    tainted.setdefault("__builtins__", set()).add("builtins.__dict__")
    coalesced = {name for name, sources in tainted.items() if len(sources) > _MAX_PROVENANCE_SOURCES}
    for name in coalesced:
        tainted[name] = _namespace_wildcard_sources({source.split(".")[0] for source in tainted[name]})
    bindings: list[tuple[str, ast.expr]] = []
    # Loop elements and parameter defaults may be string data rather than modules.
    value_bindings: list[tuple[str, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bindings.extend(_assignment_bindings(target, node.value))
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.extend(_assignment_bindings(node.target, node.value))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            if isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)) and not any(
                isinstance(item, ast.Starred) for item in node.iter.elts
            ):
                for value in node.iter.elts:
                    value_bindings.extend(_assignment_bindings(node.target, value))
            else:
                value = _IterationElement(value=node.iter)
                value_bindings.extend(_assignment_bindings(node.target, value))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            positional = args.posonlyargs + args.args
            value_bindings.extend(
                (arg.arg, default)
                for arg, default in zip(positional[len(positional) - len(args.defaults) :], args.defaults)
            )
            value_bindings.extend(
                (arg.arg, default) for arg, default in zip(args.kwonlyargs, args.kw_defaults) if default is not None
            )

    work_bindings = [
        (name, part, data_value)
        for group, data_value in ((bindings, False), (value_bindings, True))
        for name, value in group
        for part in _rhs_source_parts(value)
    ]
    dependents: dict[str, list[int]] = {}
    for index, (_, value, _) in enumerate(work_bindings):
        names = {node.id for node in ast.walk(value) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        for name in names:
            dependents.setdefault(name, []).append(index)

    pending = deque(range(len(work_bindings)))
    queued = set(pending)
    # Revisit only bindings whose input provenance changed.
    while pending:
        index = pending.popleft()
        queued.remove(index)
        name, value, data_value = work_bindings[index]
        sources = _resolve_rhs_sources(value, tainted, None, screened_calls, dangerous_calls)
        if data_value:
            sources = sources - _DATA_SOURCES
        previous = tainted.setdefault(name, set())
        updated = previous | sources
        if name in coalesced or len(updated) > _MAX_PROVENANCE_SOURCES:
            # Keep saturation absorbing; otherwise mixed container roles regenerate alternatives.
            coalesced.add(name)
            updated = _namespace_wildcard_sources({source.split(".")[0] for source in updated})
        if updated == previous:
            continue
        tainted[name] = updated
        for dependent in dependents.get(name, []):
            if dependent not in queued:
                pending.append(dependent)
                queued.add(dependent)
    return tainted


def _rhs_source_parts(node: ast.expr) -> list[ast.expr]:
    """Distribute source unions through member/constructor lookups into small work items."""
    if isinstance(node, _IterationElement):
        parts: list[ast.expr] = []
        for part in _rhs_source_parts(node.value):
            parts.append(_IterationElement(value=part, index=node.index))
        return parts
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        pending: list[ast.expr] = [node]
        parts = []
        while pending:
            operand = pending.pop()
            if isinstance(operand, ast.BinOp) and isinstance(operand.op, ast.Div):
                pending.extend((operand.right, operand.left))
            else:
                parts.extend(_rhs_source_parts(operand))
        # Normalize each operand to a Path result without rebuilding the division chain.
        return [
            part
            if isinstance(part, ast.BinOp) and isinstance(part.op, ast.Div)
            else ast.BinOp(left=part, op=ast.Div(), right=ast.Constant(value=""))
            for part in parts
        ]
    if isinstance(node, (ast.Tuple, ast.List)):
        return [
            type(node)(
                elts=[ast.Starred(value=part, ctx=item.ctx) if isinstance(item, ast.Starred) else part], ctx=node.ctx
            )
            for item in node.elts
            for part in _rhs_source_parts(item)
        ]
    if isinstance(node, ast.Dict):
        return [
            ast.Dict(keys=[key], values=[part])
            for key, value in zip(node.keys, node.values)
            for part in _rhs_source_parts(value) or [value]
        ]
    if isinstance(node, ast.BoolOp):
        return [part for value in node.values for part in _rhs_source_parts(value)]
    if isinstance(node, ast.IfExp):
        return _rhs_source_parts(node.body) + _rhs_source_parts(node.orelse)
    if isinstance(node, (ast.NamedExpr, ast.Starred)):
        return _rhs_source_parts(node.value)
    if isinstance(node, ast.Attribute):
        return [ast.Attribute(value=part, attr=node.attr, ctx=node.ctx) for part in _rhs_source_parts(node.value)]
    if isinstance(node, ast.Subscript):
        return [ast.Subscript(value=part, slice=node.slice, ctx=node.ctx) for part in _rhs_source_parts(node.value)]
    if isinstance(node, ast.Call):
        return [ast.Call(func=part, args=node.args, keywords=node.keywords) for part in _rhs_source_parts(node.func)]
    return [node]


def _assignment_bindings(target: ast.expr, value: ast.expr) -> list[tuple[str, ast.expr]]:
    """Pair literal unpacking elements before conservatively merging unknown shapes."""
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(target, ast.Starred):
        return _assignment_bindings(target.value, value)
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
        if not any(isinstance(item, ast.Starred) for item in value.elts):
            values = list(value.elts)
            starred = [index for index, item in enumerate(target.elts) if isinstance(item, ast.Starred)]
            if len(starred) == 1 and len(values) >= len(target.elts) - 1:
                start = starred[0]
                end = len(values) - (len(target.elts) - start - 1)
                values[start:end] = [ast.List(elts=values[start:end], ctx=ast.Load())]
            if len(target.elts) == len(values):
                return [
                    binding
                    for item, source in zip(target.elts, values)
                    for binding in _assignment_bindings(item, source)
                ]
    if isinstance(target, (ast.Tuple, ast.List)):
        bindings = []
        starred_index = next((index for index, item in enumerate(target.elts) if isinstance(item, ast.Starred)), None)
        for index, item in enumerate(target.elts):
            position = (
                slice(index, index - len(target.elts) + 1 or None)
                if isinstance(item, ast.Starred)
                else index
                if starred_index is None or index < starred_index
                else index - len(target.elts)
            )
            element = _IterationElement(value=value, index=position)
            item_value = ast.List(elts=[element], ctx=ast.Load()) if isinstance(item, ast.Starred) else element
            bindings.extend(_assignment_bindings(item, item_value))
        return bindings
    return []


def _assignment_target_names(target: ast.expr) -> list[ast.Name]:
    """Return only names bound by the target, never names used to evaluate a receiver or key."""
    if isinstance(target, ast.Name):
        return [target]
    if isinstance(target, ast.Starred):
        return _assignment_target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for item in target.elts for name in _assignment_target_names(item)]
    return []


def _canonical_fs_source(source: str) -> str:
    """Normalize native modules and known re-exports to filesystem policy families."""
    if source.endswith(".__builtins__"):
        return "builtins.__dict__"
    source = _STDLIB_MODULE_REEXPORTS.get(source, source)
    module, separator, member = source.partition(".")
    return _FS_MODULE_FAMILIES.get(module, module) + separator + member


def _resolve_receiver_sources(
    node: ast.AST,
    tainted: dict[str, set[str]],
    cache: dict[ast.AST, set[str]],
    screened_calls: set[str],
    dangerous_calls: set[str],
) -> set[str]:
    """Resolve each receiver node once, from children outward, after taint has stabilized."""
    pending = [(node, False)]
    while pending:
        current, ready = pending.pop()
        if current in cache:
            continue
        if ready:
            cache[current] = _resolve_rhs_sources(current, tainted, cache, screened_calls, dangerous_calls)
        else:
            pending.append((current, True))
            pending.extend((child, False) for child in ast.iter_child_nodes(current))
    return cache[node]


def _namespace_wildcard_sources(modules: set[str]) -> set[str]:
    """Include known module re-exports when a namespace member is unknown."""
    # Repeated dynamic lookups retain their origin rather than growing wildcard paths.
    modules = {module.split(".*", 1)[0] for module in modules}
    return {f"{module}.*" for module in modules} | {
        f"{target}.*" for export, target in _STDLIB_MODULE_REEXPORTS.items() if export.rsplit(".", 1)[0] in modules
    }


def _member_source(source: str, member: str) -> str:
    """Preserve known submodule paths without growing arbitrary attribute chains."""
    qualified = f"{source}.{member}"
    return _canonical_fs_source(qualified if qualified in _IPYTHON_SUBMODULES else f"{source.split('.')[0]}.{member}")


def _resolve_lookup_sources(sources: set[str], key: ast.AST) -> set[str]:
    """Resolve namespace members without treating an unknown key as a safe callable."""
    contained = {source for source in sources if source.endswith(("[]", "{}"))}
    keys = {source for source in sources if source.endswith(".__key__")}
    pairs = {source for source in sources if source.endswith(("[0]", "[1]"))}
    namespaces = {source for source in sources if source.endswith(".__dict__")}

    def literal_string(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = literal_string(node.left), literal_string(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    member = literal_string(key)
    members = (
        {_member_source(source.removesuffix(".__dict__"), member) for source in namespaces}
        if member is not None
        else _namespace_wildcard_sources({source.removesuffix(".__dict__") for source in namespaces})
    )
    index = None
    if isinstance(key, ast.Constant) and isinstance(key.value, int):
        index = key.value
    elif isinstance(key, ast.UnaryOp) and isinstance(key.op, ast.USub):
        if isinstance(key.operand, ast.Constant) and isinstance(key.operand.value, int):
            index = -key.operand.value
    return (
        (
            sources - namespaces - contained - keys - pairs
            | {source[:-2] for source in contained}
            | members
            | _iteration_sources(pairs, index)
        )
        - _DATA_SOURCES
        - _BUILTIN_DATA_TYPES
    )


def _container_sources(sources: set[str], tag: str = "[]") -> set[str]:
    """Keep sequence elements, mapping values and mapping keys distinct and bounded."""
    result = set()
    for source in sources:
        if tag != "[]" or source.endswith(_COMPLEX_SOURCE_SUFFIXES):
            if sum(source.count(marker) for marker in _CONTAINER_TAGS) >= _MAX_NAMESPACE_CONTAINER_DEPTH:
                result.update(_namespace_wildcard_sources({source.split(".")[0]}))
                continue
            source = f"{source}{tag}"
        result.add(source)
    return result


def _iteration_sources(sources: set[str], index: int | slice | None = None) -> set[str]:
    """Iterate mapping keys and sequence elements without reading mapping values."""
    positions = (
        {0, 1}
        if index is None
        else set((0, 1)[index])
        if isinstance(index, slice)
        else {index + 2 if index < 0 else index}
    )
    result = set()
    for source in sources:
        if source.endswith(("[0]", "[1]")):
            if (0 if source.endswith("[0]") else 1) in positions:
                result.add(source[:-3])
        elif not source.endswith((".__dict__", "{}")):
            result.add(source[:-2] if source.endswith("[]") else source.removesuffix(".__key__"))
    return result


def _mapping_view_sources(sources: set[str], view: str) -> set[str]:
    """Retain mapping view elements and the key/value positions of item pairs."""
    values = {source for source in sources if source.endswith("{}")}
    keys = {source for source in sources if source.endswith(".__key__")}
    namespaces = {source for source in sources if source.endswith(".__dict__")}
    unknown = sources - values - keys - namespaces
    value_sources = (
        {source[:-2] for source in values}
        | _namespace_wildcard_sources({source.removesuffix(".__dict__") for source in namespaces})
        | unknown
    )
    key_sources = {source.removesuffix(".__key__") for source in keys} | unknown
    if view == "keys":
        return _container_sources(key_sources)
    if view == "values":
        return _container_sources(value_sources)
    return _container_sources(_container_sources(key_sources, "[0]") | _container_sources(value_sources, "[1]"))


def _namespace_sources(sources: set[str]) -> set[str]:
    """Retain submodule identity without growing recursive namespace paths."""
    result = set()
    for source in sources:
        if source.endswith(".__dict__"):
            result.add(source)
            continue
        if source.endswith(_COMPLEX_SOURCE_SUFFIXES):
            source = source.split(".")[0]
        result.add(f"{source}.__dict__")
    return result


def _resolve_rhs_sources(
    node: ast.AST,
    tainted: dict[str, set[str]],
    resolved_children: dict[ast.AST, set[str]] | None = None,
    screened_calls: set[str] | None = None,
    dangerous_calls: set[str] | None = None,
) -> set[str]:
    """Resolve bounded module, callable, namespace and container provenance."""
    screened_calls = screened_calls if screened_calls is not None else _BLOCKED_FS_CALLS | _BLOCKED_DANGEROUS_CALLS
    dangerous_calls = dangerous_calls if dangerous_calls is not None else _BLOCKED_DANGEROUS_CALLS

    def resolve(child: ast.AST) -> set[str]:
        if resolved_children is not None:
            return resolved_children[child]
        return _resolve_rhs_sources(child, tainted, None, screened_calls, dangerous_calls)

    if isinstance(node, _IterationElement):
        return _iteration_sources(resolve(node.value), node.index)
    if isinstance(node, ast.Name):
        if node.id in (screened_calls - _BLOCKED_FS_CALLS) | dangerous_calls:
            return {f"unresolved.{node.id}"}
        if node.id in _DANGEROUS_CONSTRUCTORS:
            # Cell-wide bindings cannot prove that a known constructor was shadowed.
            return tainted.get(node.id, set()) | {f"{_DANGEROUS_CONSTRUCTORS[node.id]}.{node.id}"}
        if node.id in tainted:
            return tainted[node.id] - _DATA_SOURCES - _BUILTIN_DATA_TYPES
        if node.id in _FS_MODULE_FAMILIES:
            return {_FS_MODULE_FAMILIES[node.id]}
    if isinstance(node, ast.Attribute):
        value_sources = resolve(node.value)
        if node.attr == "__call__":
            return value_sources
        if node.attr == "__dict__":
            return _namespace_sources(value_sources)
        if node.attr in _MAPPING_ACCESSORS:
            return {
                source
                if source.endswith(tuple(_MAPPING_ACCESSORS.values()))
                else f"{source}{_MAPPING_ACCESSORS[node.attr]}"
                for source in value_sources
            }
        sources = {_member_source(source, node.attr) for source in value_sources} - _DATA_SOURCES - _BUILTIN_DATA_TYPES
        if not sources and node.attr in screened_calls:
            sources.add(f"unresolved.{node.attr}")
        return sources
    if isinstance(node, ast.Subscript):
        value_sources = resolve(node.value)
        sources = _resolve_lookup_sources(value_sources - {"pathlib.parents"}, node.slice)
        return sources | ({"pathlib.Path"} if "pathlib.parents" in value_sources else set())
    if isinstance(node, (ast.NamedExpr, ast.Starred)):
        return resolve(node.value)
    if isinstance(node, ast.Call):
        func_sources = resolve(node.func)
        lookup_sources = {
            source.removesuffix(".__lookup__") for source in func_sources if source.endswith(".__lookup__")
        }
        sources = _resolve_lookup_sources(lookup_sources, node.args[0]) if lookup_sources and node.args else set()
        if lookup_sources and len(node.args) > 1:
            sources.update(resolve(node.args[1]))
        for view in ("keys", "values", "items"):
            suffix = _MAPPING_ACCESSORS[view]
            receivers = {source.removesuffix(suffix) for source in func_sources if source.endswith(suffix)}
            if receivers:
                sources.update(_mapping_view_sources(receivers, view))
        if "builtins.vars" in func_sources and len(node.args) == 1:
            sources.update(_namespace_sources(resolve(node.args[0])))
        return sources | {
            source
            for source in func_sources
            if _DANGEROUS_CONSTRUCTORS.get(source.rsplit(".", 1)[-1]) == source.split(".")[0]
            or (source.startswith("pathlib.") and source.rsplit(".", 1)[-1] in _PATHLIB_PATH_RETURNING_CALLS)
        }
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return {
            "pathlib.Path" for source in resolve(node.left) | resolve(node.right) if source.split(".")[0] == "pathlib"
        }
    if isinstance(node, ast.IfExp):
        return resolve(node.body) | resolve(node.orelse)
    if isinstance(node, ast.BoolOp):
        return {source for value in node.values for source in resolve(value)}
    if isinstance(node, (ast.Tuple, ast.List)):
        sources = set()
        for item in node.elts:
            item_sources = resolve(item)
            if isinstance(item, ast.Starred):
                item_sources = _iteration_sources(item_sources)
            sources.update(_container_sources(item_sources))
        return sources
    if isinstance(node, ast.Dict):
        sources = set()
        for key, value in zip(node.keys, node.values):
            value_sources = resolve(value)
            sources.update(value_sources if key is None else _container_sources(value_sources, "{}"))
            if key is not None:
                sources.update(_container_sources(resolve(key), ".__key__"))
        return sources
    return set()


class _StringFragments:
    """Share cached concatenation prefixes without copying their contents."""

    __slots__ = ("parts",)

    def __init__(self, parts: "Iterable[str | _StringFragments]") -> None:
        self.parts = tuple(parts)


_StaticStringCache = dict[ast.AST, str | _StringFragments | None]


def _resolve_static_string(node: ast.AST, cache: Optional[_StaticStringCache] = None) -> Optional[str]:
    """Best-effort static resolution for common string-construction patterns."""
    cache = {} if cache is None else cache
    pending = [(node, False)]
    while pending:
        current, ready = pending.pop()
        if current in cache:
            continue
        resolved: str | _StringFragments | None = None
        children: list[ast.AST] = []
        if isinstance(current, ast.Constant) and isinstance(current.value, str):
            resolved = current.value
        elif isinstance(current, ast.JoinedStr):
            # Keep structure while marking unknown runtime fragments.
            parts: list[str] = []
            for value in current.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    parts.append("{expr}")
                else:
                    break
            else:
                resolved = _StringFragments(parts)
        elif isinstance(current, ast.BinOp):
            if isinstance(current.op, ast.Add):
                children = [current.left, current.right]
            elif isinstance(current.op, ast.Mod):
                children = [current.left]
        elif (
            isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute) and current.func.attr == "format"
        ):
            children = [current.func.value]

        if children:
            if not ready:
                pending.append((current, True))
                pending.extend((child, False) for child in children)
                continue
            values = [cache[child] for child in children]
            if all(value is not None for value in values):
                resolved = (
                    values[0] if len(values) == 1 else _StringFragments(value for value in values if value is not None)
                )
        cache[current] = resolved

    resolved = cache[node]
    if not isinstance(resolved, _StringFragments):
        return resolved
    chunks: list[str] = []
    fragments: list[str | _StringFragments] = [resolved]
    while fragments:
        fragment = fragments.pop()
        if isinstance(fragment, str):
            chunks.append(fragment)
        else:
            fragments.extend(reversed(fragment.parts))
    return "".join(chunks)


def _extract_dynamic_path_candidates(
    node: ast.AST,
    module_aliases: dict[str, set[str]],
    cache: Optional[_StaticStringCache] = None,
) -> list[str]:
    """Extract path-like string candidates from dynamic expressions."""
    candidates: list[str] = []

    resolved = _resolve_static_string(node, cache)
    if resolved is not None:
        candidates.append(resolved)

    # Handle os.path.join(...) when we can statically resolve enough pieces.
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
        if isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "path":
            base_obj = node.func.value.value
            if isinstance(base_obj, ast.Name):
                canonical = module_aliases.get(base_obj.id, {base_obj.id})
                if "os" in canonical:
                    part_values = [_resolve_static_string(arg, cache) for arg in node.args]
                    if part_values and part_values[0] is not None:
                        joined = part_values[0]
                        for part in part_values[1:]:
                            if part is None:
                                # Stop when the join becomes runtime-dependent.
                                break
                            if joined.endswith("/"):
                                joined = joined.rstrip("/")
                            joined = joined + "/" + part.lstrip("/")
                        candidates.append(joined)

    return candidates


def _build_disallowed_actions_description(server: "CodeExecutionServer") -> str:
    """Build a dynamic description of disallowed actions for MCP tool metadata."""
    blocked_modules = sorted(str(module) for module in server._BLOCKED_MODULES)
    blocked_calls = sorted(str(call) for call in server._BLOCKED_FS_CALLS)
    blocked_dangerous_calls = sorted(str(call) for call in getattr(server, "_BLOCKED_DANGEROUS_CALLS", set()))
    allowed_prefixes = sorted(str(prefix) for prefix in server._ALLOWED_PATH_PREFIXES)

    modules_text = ", ".join(blocked_modules) if blocked_modules else "(none)"
    calls_text = ", ".join(blocked_calls) if blocked_calls else "(none)"
    dangerous_calls_text = ", ".join(blocked_dangerous_calls) if blocked_dangerous_calls else "(none)"
    allowed_paths_text = ", ".join(allowed_prefixes) if allowed_prefixes else "(none)"

    return (
        "Disallowed actions:\n"
        f"- Blocked imports: {modules_text}\n"
        f"- Blocked calls: {calls_text}\n"
        f"- Blocked dangerous calls: {dangerous_calls_text}\n"
        "- Screened member calls need explicit receiver-result proofs; unknown receivers are rejected.\n"
        "- For regex compilation use pre-loaded agora_regex_compile(pattern, flags=0), "
        "with a str/bytes pattern and plain integer flags. Do not rebind this reserved helper.\n"
        "- Relative path traversal using '..' segments is blocked.\n"
        "- Absolute path literals are restricted. To save files for the user, use "
        "agora_output('filename') or write under AGORA_OUTPUT_DIR (both are pre-loaded "
        "kernel variables); to load data, reference it by catalog/asset "
        "id (e.g. <local>...</local>) rather than a filesystem path. Hardcoded absolute "
        f"paths are allowed only under (internal scratch): {allowed_paths_text}\n\n"
        "Auto-resolution of handles and assets:\n"
        "Handle IDs (h_xxxxxxxxxxxx) and asset tags (<type>id</type>) embedded as "
        "string literals in code are automatically detected and resolved. "
        "References must appear as complete string literals in assignments, "
        "function arguments, return values, or within list/dict/tuple/set literals. "
        "They are replaced with variables that hold the resolved object (for handles) "
        "or a Path to the cached file (for assets)."
    )


async def _publish_job_finished_when_done(server: "CodeExecutionServer", session_id: str, job_id: str) -> None:
    """Emit a ``job_finished`` activity event once a background job terminates."""
    try:
        final = await server.session_manager.await_background_job(job_id)
    except Exception:
        return
    if final is None:
        return

    # Flush tool-call trace from the kernel before publishing the event,
    # so the activity UI can display which domain tools were invoked.
    tool_calls: list[dict] = []
    if server._tool_tracing_active(session_id):
        from .tool_proxy import FLUSH_SNIPPET

        try:
            trace_result = await server.session_manager.execute_code_for_job_kernel(
                job_id, session_id=session_id, code=FLUSH_SNIPPET, timeout=10
            )
            if trace_result is not None:
                stdout, _stderr, success, _displays, _artifacts = trace_result
                if success and stdout:
                    raw_calls = json.loads(stdout.strip())
                    tool_calls = [ToolCallRecord(**record).model_dump() for record in raw_calls]
        except Exception:
            LOGGER.debug("Failed to flush tool-call trace for job_finished event (job %s)", job_id)

    server.activity_publisher.publish_nowait(
        {
            "type": "job_finished",
            "description": f"job {job_id} {final.get('status', 'unknown')}",
            "session_id": session_id,
            "job_id": job_id,
            "success": bool(final.get("success")),
            "stdout": final.get("stdout"),
            "stderr": final.get("stderr"),
            "error": final.get("error"),
            "duration_ms": (
                float(final.get("elapsed_seconds", 0.0)) * 1000.0 if final.get("elapsed_seconds") is not None else None
            ),
            "tool_calls": tool_calls,
        }
    )


def build_tool(server: "CodeExecutionServer") -> "Callable[..., Awaitable[str]]":
    """Setup the general code execution tool."""

    async def execute_code_tool(
        ctx: Context,
        code: str,
        description: str = "",
        timeout: int = server.default_timeout,
        execution_session_id: Optional[str] = None,
    ) -> str:
        """
        Execute Python code in the isolated environment with persistent state.

        Before executing, set ``description`` to a one-sentence summary of what
        this code does and why — for example,
        ``"Compute molecular descriptors for the candidate library"``. The
        description is surfaced to the end-user watching the server's activity
        feed so they can follow along with the agent's reasoning. Keep it short
        and human-readable; leave it empty only for trivial follow-ups (e.g. a
        ``print(result)`` after a previous call).

        Handle IDs (``h_xxxxxxxxxxxx``) and asset tags (``<type>id</type>``)
        embedded as string literals in the code are automatically detected and
        resolved.  Each matched literal is replaced with a synthetic variable
        that holds the resolved object (for handles) or a ``Path`` to the
        cached file (for assets).  References must appear as complete string
        literals in assignments, function arguments, return statements, or
        container literals (list/dict/tuple/set).

        Saving files for the user: write to ``AGORA_OUTPUT_DIR`` (available as
        both an env var and a bare Python variable in the kernel).  The
        ``agora_output(filename)`` helper is pre-loaded and returns the full
        path — prefer it over f-strings.  Files written there are registered
        as publishable artifacts.  To make a file downloadable in the user's
        browser, send it with the send tool using ``to="user"``
        — but only do so when the user explicitly
        asks for a download or export.
        Files written elsewhere (e.g. ``/tmp``) stay inside the kernel
        container and are not visible to the user.
        Example::

            df.to_csv(agora_output("results.csv"), index=False)

        Managing output size: stdout from your code is returned in the MCP
        response and consumed as agent context.  Keep printed output concise:

        - Never ``print()`` an entire DataFrame, large list, or raw API
          response.  Use ``.head()``, ``.shape``, ``len()``, slicing, or
          ``.describe()`` to summarize.
        - Store large results in variables and inspect them with targeted
          follow-up calls (e.g. ``print(df.columns.tolist())``).
        - For data meant for the user, write to ``AGORA_OUTPUT_DIR`` and
          publish — do not dump it to stdout.
        - If output exceeds the server's truncation threshold it will be
          clipped, but you should proactively avoid hitting that limit.

        **Adaptive execution:** This server may promote long-running code to
        background execution automatically. If a response contains
        ``"promoted": true``, the code is still running — use the tool named
        in ``poll_tool`` with the returned ``job_id`` to retrieve results.

        Args:
            code: Python code to execute
            description: One-sentence summary of what the code does (shown in
                the activity UI). Optional but strongly recommended.
            timeout: Execution timeout in seconds (max: {max_timeout}). Omit
                it to use the server's configured default. In adaptive mode,
                an explicit timeout must be greater than the promotion
                threshold.
            execution_session_id: Existing execution session to resume. Use the
                ``session_id`` returned by an earlier execution or session
                management tool. The caller must own the session. Unknown or
                expired IDs fail; they never create a new session. Temporary
                child sessions returned by parallel_execute are reserved for
                their batch and cannot be resumed; use the parent session or
                a new session for follow-up work.

        Returns:
            JSON string with either an inline execution result (stdout, stderr,
            success, session_id) or a background job handle (job_id, status,
            poll_tool, session_id).  A job handle is returned when the server's
            ``execution_mode`` is ``async_only``, or when ``adaptive`` mode
            promotes a long-running execution.
        """
        # Extract session_id from fastmcp Context
        session_id = None
        if ctx:
            try:
                session_id = ctx.session_id
            except (RuntimeError, AttributeError):
                pass

        session = None
        publish_activity = server.activity_publisher.publish_nowait
        catalog_resolution = None
        catalog_resolution_entered = False
        catalog_resolution_suspension = None
        catalog_resolution_suspension_entered = False
        session_resource_operation = None
        session_resource_operation_entered = False
        try:
            # Restore auth ContextVars using the MCP transport session id
            server._restore_auth_context_for_mcp_session(session_id)

            if timeout <= 0:
                raise ValueError("Timeout must be greater than 0 seconds.")
            timeout = min(timeout, server.max_timeout)

            execution_mode = server.server_config.execution_mode
            promotion_threshold_s = server.server_config.promotion_threshold_s
            if execution_mode == "adaptive" and timeout <= promotion_threshold_s:
                raise ValueError(
                    f"Timeout ({timeout}s) must be greater than the adaptive promotion threshold "
                    f"({promotion_threshold_s}s). Omit timeout to use the configured default "
                    f"of {server.default_timeout}s."
                )

            if execution_session_id is not None:
                if not execution_session_id:
                    raise ValueError("execution_session_id must be a non-empty session id.")
                session = await server._get_existing_session(execution_session_id)
            else:
                session = await server._get_or_create_session(server.get_tool_name(), session_id=session_id)
            publish_activity = server.activity_publisher.bind_session(session)
            server._validate_execution_session(session)
            session_resource_operation = server.session_manager.session_resource_operation(
                session.session_id, expected_generation=session.lifecycle_generation
            )
            await session_resource_operation.__aenter__()
            session_resource_operation_entered = True
            set_current_session(session)
            catalog_binding = session.extensions.get("catalog")
            bind_request_snapshot = getattr(getattr(catalog_binding, "resolver", None), "bind_request_snapshot", None)
            if callable(bind_request_snapshot):
                catalog_resolution = bind_request_snapshot()
                catalog_resolution.__enter__()
                catalog_resolution_entered = True

            # Inject tool proxies on first use of this session
            await server._inject_tool_proxies(session.session_id)

            # --- Auto-extract assets from code ---
            # Single-pass extraction: refs is the deduplicated list,
            # all_occurrences maps each value to every matching AST node,
            # code_names is the set of all identifiers in user code.
            tree = await _run_validation(server, _parse_code_for_validation, server, code)
            refs, all_occurrences, code_names = await asyncio.to_thread(extract_references, tree)

            preamble_lines: list[str] = []
            all_replacements: list[tuple[ast.Constant, str]] = []
            asset_counter = 0
            has_assets = False

            # Build the set of names to avoid from user code
            occupied_names = code_names

            for _, kind, value in refs:
                var_name, asset_counter = generate_safe_varname(
                    _VAR_PREFIX_ASSET,
                    asset_counter,
                    occupied_names,
                )
                has_assets = True

                # Resolve asset to cache path (fail fast)
                cache_path = await session.data_manager.get_cache_path(value)
                preamble_lines.extend(build_asset_preamble(var_name, str(cache_path)))
                LOGGER.debug(f"Auto-extracted asset '{value}' -> {var_name}")

                # Use pre-collected occurrences (no re-parse needed)
                for occ_node, _ in all_occurrences.get(value, []):
                    all_replacements.append((occ_node, var_name))

            if all_replacements:
                source_lines = io.StringIO(code, newline="").readlines()
                source_lines = replace_literals_in_source(source_lines, all_replacements)
                code = "".join(source_lines)

            if preamble_lines:
                # Emit the pathlib import once if any assets were extracted
                if has_assets:
                    preamble_lines.insert(0, ASSET_PATHLIB_IMPORT)
                preamble = "\n".join(preamble_lines) + "\n\n"
                code = insert_asset_preamble(code, preamble, tree)

            suspend_request_snapshot = getattr(
                getattr(catalog_binding, "resolver", None),
                "suspend_request_snapshot",
                None,
            )
            if callable(suspend_request_snapshot):
                catalog_resolution_suspension = suspend_request_snapshot()
                catalog_resolution_suspension.__enter__()
                catalog_resolution_suspension_entered = True

            LOGGER.info(f"Auto-extraction: {asset_counter} asset(s)")

            LOGGER.info(
                f"Executing code in {server.server_config.name} environment "
                f"(session={session.session_id[:8]}, timeout={timeout}s, "
                f"mode={server.server_config.execution_mode})"
            )

            check_tool_name = f"{server.server_config.name}_check_job"

            # --- async_only: always submit as background ---
            if execution_mode == "async_only":
                job_result = await server._execute_code_background(code, timeout)
                if description:
                    job_result["description"] = description
                job_result["poll_tool"] = check_tool_name
                job_result["message"] = (
                    f"Code submitted for background execution. "
                    f"Poll with {check_tool_name}(job_id='{job_result.get('job_id')}')."
                )
                server.session_manager.update_session(session.session_id, session)
                bg_session_id = session.session_id
                bg_job_id = job_result.get("job_id")
                publish_activity(
                    {
                        "type": "job_started",
                        "description": description,
                        "code": code,
                        "session_id": bg_session_id,
                        "job_id": bg_job_id,
                    }
                )
                if bg_job_id:
                    asyncio.create_task(
                        _publish_job_finished_when_done(server, bg_session_id, bg_job_id),
                        name=f"activity-job-finished-{bg_job_id}",
                    )
                return json.dumps(job_result, indent=2)

            # --- adaptive: sync with promotion to background ---
            if execution_mode == "adaptive":
                adaptive_result = await server._execute_code_with_promotion(
                    code, timeout, server.server_config.promotion_threshold_s
                )
                if isinstance(adaptive_result, dict):
                    # Promoted to background
                    if description:
                        adaptive_result["description"] = description
                    adaptive_result["poll_tool"] = check_tool_name
                    adaptive_result["message"] = (
                        f"Execution exceeded {server.server_config.promotion_threshold_s}s "
                        f"and was promoted to background. "
                        f"Poll with {check_tool_name}(job_id='{adaptive_result.get('job_id')}')."
                    )
                    server.session_manager.update_session(session.session_id, session)
                    bg_session_id = session.session_id
                    bg_job_id = adaptive_result.get("job_id")
                    publish_activity(
                        {
                            "type": "job_started",
                            "description": description,
                            "code": code,
                            "session_id": bg_session_id,
                            "job_id": bg_job_id,
                        }
                    )
                    if bg_job_id:
                        asyncio.create_task(
                            _publish_job_finished_when_done(server, bg_session_id, bg_job_id),
                            name=f"activity-job-finished-{bg_job_id}",
                        )
                    return json.dumps(adaptive_result, indent=2)
                # Completed within threshold — adaptive_result is a CodeExecutionResult
                result = adaptive_result
                result.description = description
                server.session_manager.update_session(session.session_id, session)
                # Fall through to the sync result formatting below

            else:
                # --- sync (default): block until completion ---
                result = await server._execute_code_with_tracing(code, timeout)
                result.description = description
                server.session_manager.update_session(session.session_id, session)

            # Publish activity event (best-effort; no-op when ACTIVITY_UI_URL is unset).
            # Artifact download URLs are no longer emitted here — agents use the
            # send tool with to="user" to explicitly surface files.
            publish_activity(
                {
                    "type": "code_executed" if result.success else "code_failed",
                    "description": description,
                    "code": code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "success": result.success,
                    "duration_ms": result.execution_time * 1000.0,
                    "tool_calls": [tc.model_dump() for tc in result.tool_calls],
                    "error": result.error,
                    "session_id": session.session_id,
                    "displays": result.displays,
                    # Saved files surfaced as a reminder + direct download button
                    # in the feed (downloads require the session owner's auth).
                    "saved_files": _saved_files_for_event(server, session.session_id, result.artifacts),
                }
            )

            # Return result with session_id.  ``displays`` are excluded (rich
            # payloads ride the activity event).  Lightweight artifact names are
            # included so the agent knows what files are available for publishing
            # via <gui>name</gui>.
            result_dict = _agent_execution_payload(result, include_failed_tool_calls=True)
            # Strip download tokens from artifact metadata — agent only needs
            # names/sizes to decide what to publish.
            result_dict["artifacts"] = [
                {"name": a["name"], "size_bytes": a["size_bytes"], "mime_type": a["mime_type"]}
                for a in result.artifacts
            ]
            # Nudge the agent to surface saved files to the user.  A save is an
            # intentional act, so default to offering a download rather than
            # staying silent — but publishing still waits for the user's OK
            # (the file is otherwise invisible to them).
            if result.success and result_dict["artifacts"]:
                names = ", ".join(a["name"] for a in result_dict["artifacts"])
                send_tool = f"{server.server_config.name}_send"
                result_dict["note"] = (
                    f"Saved {len(result_dict['artifacts'])} file(s) to AGORA_OUTPUT_DIR: {names}. "
                    "The user can download these directly from the activity feed. Mention them, and "
                    f'if a shareable link is wanted, use {send_tool}(data_ref="filename", to="user").'
                )
            result_dict["session_id"] = session.session_id
            return json.dumps(result_dict, indent=2)
        except HTTPException as e:
            if e.status_code == 429 and isinstance(e.detail, dict):
                return json.dumps(e.detail, indent=2)
            LOGGER.error(f"Execution failed: {e}", exc_info=True)
            error_result = CodeExecutionResult(success=False, error=str(e), description=description)
            error_dict = _agent_execution_payload(error_result)
            if session:
                error_dict["session_id"] = session.session_id
            publish_activity(
                {
                    "type": "code_failed",
                    "description": description,
                    "code": code,
                    "success": False,
                    "error": str(e),
                    "session_id": session.session_id if session else None,
                }
            )
            return json.dumps(error_dict, indent=2)
        except Exception as e:
            LOGGER.error(f"Execution failed: {e}", exc_info=True)
            error_result = CodeExecutionResult(success=False, error=str(e), description=description)
            error_dict = _agent_execution_payload(error_result)
            if session:
                error_dict["session_id"] = session.session_id
            publish_activity(
                {
                    "type": "code_failed",
                    "description": description,
                    "code": code,
                    "success": False,
                    "error": str(e),
                    "session_id": session.session_id if session else None,
                }
            )
            return json.dumps(error_dict, indent=2)
        finally:
            exc_type, exc_value, exc_traceback = sys.exc_info()
            try:
                try:
                    if catalog_resolution_suspension_entered:
                        catalog_resolution_suspension.__exit__(exc_type, exc_value, exc_traceback)
                except Exception as cleanup_error:
                    LOGGER.warning(
                        "Failed to restore catalog request snapshot with %s; execution result is retained.",
                        type(cleanup_error).__name__,
                    )
                try:
                    if catalog_resolution_entered:
                        catalog_resolution.__exit__(exc_type, exc_value, exc_traceback)
                except Exception as cleanup_error:
                    LOGGER.warning(
                        "Failed to close catalog request snapshot with %s; execution result is retained.",
                        type(cleanup_error).__name__,
                    )
            finally:
                if session:
                    set_current_session(None)
                try:
                    if session_resource_operation_entered:
                        await session_resource_operation.__aexit__(None, None, None)
                finally:
                    server._clear_auth_context()

    return execute_code_tool


def build_check_job_tool(server: "CodeExecutionServer") -> "Callable[..., Awaitable[str]]":
    """Build a tool that checks status/output for a background code-execution job."""

    async def check_job_tool(ctx: Context, job_id: str) -> str:
        """Check the status of a background code-execution job.

        Jobs are created when execution_mode is 'async_only' or when
        'adaptive' mode promotes a long-running execution to background.
        """
        mcp_session_id = None
        if ctx:
            try:
                mcp_session_id = ctx.session_id
            except (RuntimeError, AttributeError):
                pass

        try:
            server._restore_auth_context_for_mcp_session(mcp_session_id)
            caller_identity = get_current_user_identity()
            # Pass caller_identity so that missing-job and unauthorized-access both
            # raise ValueError("Job … not found"), preventing job-id existence probing.
            try:
                status = server.session_manager.check_background_job(job_id, caller_identity=caller_identity)
            except ValueError:
                batch_id = await server._get_parallel_job_batch_id(job_id, caller_identity=caller_identity)
                if batch_id:
                    check_batch_name = f"{server.server_config.name}_check_batch"
                    raise ValueError(
                        f"Job {job_id} belongs to parallel batch {batch_id}; "
                        f"use {check_batch_name}(batch_id='{batch_id}') to poll it"
                    ) from None
                raise
            # Drop artifacts from the agent's view, matching the foreground
            # execute_code path: the user — not the agent — downloads files,
            # and the URLs already ride the job_finished activity event.
            status.pop("artifacts", None)

            status.pop("tool_calls", None)

            return json.dumps(status, indent=2)
        except Exception as e:
            LOGGER.error(f"check_job failed: {e}", exc_info=True)
            return json.dumps({"success": False, "error": str(e)}, indent=2)
        finally:
            server._clear_auth_context()

    return check_job_tool
