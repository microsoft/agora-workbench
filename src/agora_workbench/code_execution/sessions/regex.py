"""Install the reserved regex compiler before a kernel accepts submitted cells."""

import asyncio
import inspect


def _bootstrap_regex_helper():
    import ast
    import builtins
    import copyreg
    import importlib.util
    import inspect
    import re
    import sys
    import types
    import uuid

    from IPython import get_ipython
    from IPython.core.error import InputRejected

    shell = get_ipython()
    name = "_agora_regex_" + uuid.uuid4().hex
    pattern_type = type(re.compile(""))
    pattern_reducer = copyreg.dispatch_table.get(pattern_type)
    try:
        if hasattr(re, "__path__"):
            spec = importlib.util.spec_from_file_location(
                name, re.__file__, submodule_search_locations=list(re.__path__)
            )
            if spec is None or spec.loader is None:
                raise RuntimeError("Cannot load the trusted regex compiler")
            package = importlib.util.module_from_spec(spec)
            sys.modules[name] = package
            spec.loader.exec_module(package)
            package._compiler._sre = types.SimpleNamespace(**vars(package._compiler._sre))
        else:
            # Before 3.11 the compiler/parser are separate, absolute imports.
            # Give their fresh module graph its own import table and native API.
            private_modules = {}
            original_import = builtins.__import__
            native = original_import("_sre")
            native_copy = types.ModuleType("_sre")
            native_copy.__dict__.update(vars(native))
            private_modules["_sre"] = native_copy

            def private_import(module, globals=None, locals=None, fromlist=(), level=0):
                if level == 0 and module in {"re", "sre_compile", "sre_parse", "sre_constants", "_sre"}:
                    return load_private(module)
                return original_import(module, globals, locals, fromlist, level)

            def load_private(module):
                if module not in private_modules:
                    spec = importlib.util.find_spec(module)
                    if spec is None or spec.loader is None:
                        raise RuntimeError("Cannot load the trusted regex compiler")
                    source = spec.loader.get_source(module)
                    if source is None or spec.origin is None:
                        raise RuntimeError("Cannot read the trusted regex compiler")
                    fresh = types.ModuleType(name + "_" + module)
                    fresh.__file__ = spec.origin
                    fresh.__builtins__ = dict(vars(builtins), __import__=private_import)
                    private_modules[module] = fresh
                    sys.modules[fresh.__name__] = fresh
                    exec(compile(source, spec.origin, "exec"), fresh.__dict__)
                return private_modules[module]

            package = load_private("re")
    finally:
        if pattern_reducer is None:
            copyreg.dispatch_table.pop(pattern_type, None)
        else:
            copyreg.dispatch_table[pattern_type] = pattern_reducer
        for module_name in tuple(sys.modules):
            if module_name == name or module_name.startswith((name + ".", name + "_")):
                del sys.modules[module_name]

    private_compile = package.compile
    pattern_error = package.error
    type_of, is_instance, tuple_type = type, isinstance, tuple
    string_type, bytes_type, integer_type = str, bytes, int
    type_error, value_error, input_rejected = TypeError, ValueError, InputRejected
    code_type = types.CodeType
    can_replace_code = hasattr(code_type, "replace")
    named_expr_type = getattr(ast, "NamedExpr", ())
    marker = "agora-regex-dispatch-" + uuid.uuid4().hex
    token_marker = "agora-regex-token-" + uuid.uuid4().hex
    token = object()
    copy_location = ast.copy_location
    base_visit = ast.NodeTransformer.visit
    base_generic_visit = ast.NodeTransformer.generic_visit

    def compile_pattern(pattern, flags=0):
        kind = type_of(pattern)
        if (kind is not string_type and kind is not bytes_type) or type_of(flags) is not integer_type:
            raise type_error("agora_regex_compile requires a str/bytes pattern and integer flags")
        try:
            return private_compile(pattern, flags)
        except pattern_error as error:
            raise value_error(string_type(error)) from None

    def dispatch(target):
        return compile_pattern if target is token else target

    def constant(value, node):
        index = ast.Constant(value=0)
        if sys.version_info < (3, 9):
            index = ast.Index(value=index)
        return copy_location(
            ast.Subscript(
                # Avoid constant folding into a string call before binding.
                value=ast.List(elts=[ast.Constant(value=value)], ctx=ast.Load()),
                slice=index,
                ctx=ast.Load(),
            ),
            node,
        )

    class RegexBinding(ast.NodeTransformer):
        def visit(self, node):
            if (
                is_instance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == "agora_regex_compile"
                or is_instance(node, ast.arg)
                and node.arg == "agora_regex_compile"
                or is_instance(node, ast.alias)
                and (node.asname or node.name.split(".")[0]) == "agora_regex_compile"
            ):
                raise input_rejected("agora_regex_compile cannot be rebound")
            return base_visit(self, node)

        def visit_Call(self, node):
            pending = [node.func]
            selected = False
            while pending:
                target = pending.pop()
                if is_instance(target, ast.Name) and target.id == "agora_regex_compile":
                    selected = True
                elif is_instance(target, ast.IfExp):
                    pending.extend((target.body, target.orelse))
                elif is_instance(target, ast.BoolOp):
                    pending.extend(target.values)
                elif is_instance(target, named_expr_type):
                    pending.append(target.value)
            node = base_generic_visit(self, node)
            if selected:
                target = node.func
                node.func = copy_location(ast.Call(func=constant(marker, target), args=[target], keywords=[]), target)
            return node

        def visit_Attribute(self, node):
            if is_instance(node.value, ast.Name) and node.value.id == "agora_regex_compile":
                raise input_rejected("agora_regex_compile is a callable-only reserved helper")
            return base_generic_visit(self, node)

        def visit_Name(self, node):
            if node.id != "agora_regex_compile":
                return node
            if not is_instance(node.ctx, ast.Load):
                raise input_rejected("agora_regex_compile cannot be rebound")
            return constant(token_marker, node)

    def bind(value):
        if is_instance(value, code_type):
            constants = tuple_type(bind(item) for item in value.co_consts)
            if can_replace_code:
                return value.replace(co_consts=constants)
            return code_type(
                value.co_argcount,
                value.co_kwonlyargcount,
                value.co_nlocals,
                value.co_stacksize,
                value.co_flags,
                value.co_code,
                constants,
                value.co_names,
                value.co_varnames,
                value.co_filename,
                value.co_name,
                value.co_firstlineno,
                value.co_lnotab,
                value.co_freevars,
                value.co_cellvars,
            )
        if is_instance(value, tuple_type):
            return tuple_type(bind(item) for item in value)
        if type_of(value) is string_type and value == marker:
            return dispatch
        if type_of(value) is string_type and value == token_marker:
            return token
        return value

    original_run_code = shell.run_code

    if inspect.iscoroutinefunction(original_run_code):

        async def async_run_code(code_obj, *args, **kwargs):
            return await original_run_code(bind(code_obj), *args, **kwargs)

        run_code = async_run_code
    else:

        def sync_run_code(code_obj, *args, **kwargs):
            return original_run_code(bind(code_obj), *args, **kwargs)

        run_code = sync_run_code

    shell.ast_transformers.append(RegexBinding())
    shell.run_code = run_code
    # The public token exposes no mutable implementation object. Only compiler
    # generated call sites receive the private dispatcher constant.
    shell.user_ns["agora_regex_compile"] = token


REGEX_BOOTSTRAP = (
    inspect.getsource(_bootstrap_regex_helper) + "\n_bootstrap_regex_helper()\ndel _bootstrap_regex_helper\n"
)


async def install_regex_helper(kernel_client) -> None:
    """Fail kernel startup if its trusted compiler cannot be installed."""
    msg_id = kernel_client.execute(REGEX_BOOTSTRAP, silent=True, store_history=False)

    async def wait_for_reply():
        while True:
            reply = await kernel_client.get_shell_msg(timeout=30)
            if reply.get("parent_header", {}).get("msg_id") == msg_id:
                if reply.get("content", {}).get("status") != "ok":
                    error = reply.get("content", {})
                    raise RuntimeError(
                        "Failed to install the trusted regex helper: "
                        + str(error.get("ename", "Error"))
                        + ": "
                        + str(error.get("evalue", "unknown error"))
                    )
                return

    await asyncio.wait_for(wait_for_reply(), timeout=30)
