"""Read the requirements the nox sessions of noxfile.py install, without running it.

Running the noxfile imports nox, which the unlocked lanes do not install.
"""

import ast
from pathlib import Path


def read_literal_arguments(function: str, call: str) -> list[str]:
    """Read the string literals passed to a call inside a noxfile function.

    Parameters
    ----------
    function
        The name of the function in noxfile.py, a session or a helper.
    call
        The callee as written, such as ``session.install``.

    Returns
    -------
    list of str
        The positional string literals of every such call, in order.
    """
    tree = ast.parse(Path("noxfile.py").read_text())
    (node,) = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function
    ]
    return [
        argument.value
        for found in ast.walk(node)
        if isinstance(found, ast.Call) and ast.unparse(found.func) == call
        for argument in found.args
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    ]
