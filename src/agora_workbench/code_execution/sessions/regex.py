"""Install the reserved regex compiler before a kernel accepts submitted cells."""

import asyncio
import inspect


def _bootstrap_regex_helper():
    import ast
    import copyreg
    import importlib.util
    import re
    import sys
    import types
    import uuid

    from IPython import get_ipython
    from IPython.core.error import InputRejected

    shell = get_ipython()
    name = "_agora_regex_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, re.__file__, submodule_search_locations=list(re.__path__))
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load the trusted regex compiler")
    package = importlib.util.module_from_spec(spec)
    pattern_reducer = copyreg.dispatch_table.get(re.Pattern)
    sys.modules[name] = package
    try:
        spec.loader.exec_module(package)
        # Native entry points must not follow later mutations of shared _sre.
        package._compiler._sre = types.SimpleNamespace(**vars(package._compiler._sre))
    finally:
        if pattern_reducer is None:
            copyreg.dispatch_table.pop(re.Pattern, None)
        else:
            copyreg.dispatch_table[re.Pattern] = pattern_reducer
        for module_name in tuple(sys.modules):
            if module_name == name or module_name.startswith(name + "."):
                del sys.modules[module_name]

    private_compile = package.compile
    pattern_error = package.error
    type_of, is_instance, tuple_type = type, isinstance, tuple
    string_type, bytes_type, integer_type = str, bytes, int
    type_error, value_error, input_rejected = TypeError, ValueError, InputRejected
    code_type = types.CodeType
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
        return copy_location(
            ast.Subscript(
                # Avoid constant folding into a string call before binding.
                value=ast.List(elts=[ast.Constant(value=value)], ctx=ast.Load()),
                slice=ast.Constant(value=0),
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
                elif is_instance(target, ast.NamedExpr):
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
            return value.replace(co_consts=tuple_type(bind(item) for item in value.co_consts))
        if is_instance(value, tuple_type):
            return tuple_type(bind(item) for item in value)
        if type_of(value) is string_type and value == marker:
            return dispatch
        if type_of(value) is string_type and value == token_marker:
            return token
        return value

    original_run_code = shell.run_code

    async def run_code(code_obj, *args, **kwargs):
        return await original_run_code(bind(code_obj), *args, **kwargs)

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
                    raise RuntimeError("Failed to install the trusted regex helper")
                return

    await asyncio.wait_for(wait_for_reply(), timeout=30)
