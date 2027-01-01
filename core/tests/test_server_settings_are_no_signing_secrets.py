# SPDX-License-Identifier: BUSL-1.1
"""No setting the server reads for itself can be named as a signing secret.

A webhook subscription and a push endpoint name their signing secret by the
name of an environment variable. The settings of the server itself are closed
to that -- as one explicit set in :mod:`procworks.outbox`, not as a prefix,
so that an installation's own ``PROCWORKS_WEBHOOK_SECRET`` stays usable.

A set written by hand is only as good as its upkeep. This test therefore
reads the source of the package and collects every environment variable the
code asks for; each of them must be in the set, and the set must hold nothing
else. A setting added tomorrow fails here until it is entered.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import procworks
from procworks.outbox import _SECRET_REF_NEVER, _SERVER_SETTINGS, secret_ref_allowed

_PACKAGE = Path(procworks.__file__).resolve().parent

#: A complete variable name under the product's prefix (a name that ends in an
#: underscore is a prefix of several, e.g. a namespace of signing secrets).
_OWN_NAME = re.compile(r"PROCWORKS_[A-Z0-9_]*[A-Z0-9]")

#: Functions that look a variable up by a name handed to them, and are meant
#: to: they resolve a *reference* an operator configured (a signing secret, a
#: connection's credentials). What they may read is decided where the
#: reference is accepted, not here.
_BY_REFERENCE = {("outbox.py", "_resolve_secret"), ("connections.py", "_env_secret")}


def _is_environ(node: ast.AST) -> bool:
    """``os.environ`` (or a bare ``environ``)."""

    if isinstance(node, ast.Attribute) and node.attr == "environ":
        return isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "environ"


def _lookup_key(node: ast.AST) -> ast.expr | None:
    """The key expression if ``node`` asks the environment for one variable.

    Recognised: ``os.environ.get(key, ...)``, ``os.getenv(key, ...)``,
    ``os.environ[key]`` and ``key in os.environ``.
    """

    if isinstance(node, ast.Call) and node.args:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and _is_environ(func.value):
            return node.args[0]
        if isinstance(func, ast.Attribute) and func.attr == "getenv":
            return node.args[0]
        if isinstance(func, ast.Name) and func.id == "getenv":
            return node.args[0]
    if isinstance(node, ast.Subscript) and _is_environ(node.value):
        return node.slice
    if isinstance(node, ast.Compare) and len(node.comparators) == 1:
        if isinstance(node.ops[0], (ast.In, ast.NotIn)) and _is_environ(node.comparators[0]):
            return node.left
    return None


def _text(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


#: The two sets of closed names. Neither is a place where the server reads a
#: variable (:func:`_without_the_set_itself`).
_CLOSED_SETS = ("_SERVER_SETTINGS", "_SECRET_REF_NEVER")


def _without_the_set_itself(tree: ast.Module) -> ast.Module:
    """Drop the definitions of the closed sets from a module's tree.

    The entries of ``_SERVER_SETTINGS`` are complete variable names too;
    counted as "read", they would vouch for themselves and a name nothing
    reads could never be found. The entries of ``_SECRET_REF_NEVER`` are by
    definition names the server does **not** read: counted as "read", a name
    of the stack under the product's prefix would be demanded in the other
    set as well, which the two sets exclude.

    :param tree: a parsed module; changed in place.
    :returns: the same tree without the assignments to :data:`_CLOSED_SETS`
        on module level.
    """

    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in _CLOSED_SETS for t in node.targets)
        )
    ]
    return tree


def _collect() -> tuple[set[str], set[tuple[str, str]], list[str]]:
    """Read the package source.

    :returns: the variable names the code asks the environment for; the
        functions that look up a name handed to them whose callers do not all
        pass a fixed name (``(file, function)``); and every use of
        ``os.environ`` that is none of the recognised single lookups.
    """

    trees = {
        path: _without_the_set_itself(ast.parse(path.read_text(encoding="utf-8")))
        for path in _PACKAGE.rglob("*.py")
    }
    names: set[str] = set()
    by_parameter: dict[str, tuple[str, str]] = {}
    unknown_uses: list[str] = []

    for path, tree in trees.items():
        # Names bound to one fixed text anywhere in the file (constants of the
        # module, a local ``name = "..."`` before the lookup).
        fixed: dict[str, str] = {}
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            value = _text(getattr(node, "value", None))
            for target in targets:
                if isinstance(target, ast.Name) and value is not None:
                    fixed[target.id] = value
            # Every complete name under the product's prefix, wherever it
            # stands -- also as the argument of a helper that reads it.
            literal = _text(node)
            if literal is not None and _OWN_NAME.fullmatch(literal):
                names.add(literal)

        handled: set[int] = set()
        for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)] + [tree]:
            parameters = (
                {a.arg for a in function.args.args + function.args.kwonlyargs}
                if isinstance(function, ast.FunctionDef)
                else set()
            )
            for node in ast.walk(function):
                key = _lookup_key(node)
                if key is None or id(node) in handled:
                    continue
                handled.add(id(node))
                for part in ast.walk(node):
                    if _is_environ(part):
                        handled.add(id(part))
                text = _text(key)
                if text is None and isinstance(key, ast.Name):
                    if key.id in parameters and isinstance(function, ast.FunctionDef):
                        by_parameter[function.name] = (path.name, function.name)
                        continue
                    text = fixed.get(key.id)
                if text is None and isinstance(key, ast.Attribute):
                    text = fixed.get(key.attr)
                assert text is not None, (
                    f"{path.name}:{node.lineno}: cannot tell which variable is read here"
                )
                names.add(text)
        for node in ast.walk(tree):
            if _is_environ(node) and id(node) not in handled:
                unknown_uses.append(f"{path.name}:{node.lineno}")

    # A helper that reads the name it is handed: the fixed names its callers
    # pass are read by the server; a caller passing anything else makes it a
    # lookup by reference.
    open_helpers: set[tuple[str, str]] = set()
    for tree in trees.values():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            called = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if called not in by_parameter:
                continue
            text = _text(node.args[0])
            if text is None:
                open_helpers.add(by_parameter[called])
            else:
                names.add(text)
    return names, open_helpers, unknown_uses


def test_the_collector_understands_every_use_of_the_environment() -> None:
    _, open_helpers, unknown_uses = _collect()

    assert unknown_uses == [], (
        "the environment is used in a way this test cannot read (pass a fixed "
        f"name to os.environ.get / os.getenv / os.environ[...]): {unknown_uses}"
    )
    assert open_helpers == _BY_REFERENCE, (
        "a function reads a variable whose name is not fixed in the code; "
        "either pass fixed names or decide deliberately that it resolves an "
        f"operator's reference: {sorted(open_helpers ^ _BY_REFERENCE)}"
    )


def test_every_setting_the_server_reads_is_closed_as_a_signing_secret() -> None:
    read, _, _ = _collect()

    missing = sorted(read - _SERVER_SETTINGS)
    assert missing == [], (
        "the server reads these variables itself, so no secret reference may "
        f"name them -- enter them in procworks.outbox._SERVER_SETTINGS: {missing}"
    )
    stale = sorted(_SERVER_SETTINGS - read)
    assert stale == [], (
        "these names are closed as server settings, but the server no longer "
        f"reads them -- remove them from procworks.outbox._SERVER_SETTINGS: {stale}"
    )
    assert len(read) > 40  # the collector really found the settings
    assert {"DATABASE_URL", "PROCWORKS_AUTH", "PROCWORKS_JWT_HS256_SECRET"} <= read


def test_the_closed_names_are_closed_in_every_way() -> None:
    for name in sorted(_SERVER_SETTINGS | _SECRET_REF_NEVER):
        for spelling in (name, name.lower()):
            assert secret_ref_allowed(spelling) is False, spelling
            assert secret_ref_allowed(spelling, stored=True) is False, spelling
    # The two sets do not overlap: one is read by the server, the other never.
    assert not _SERVER_SETTINGS & _SECRET_REF_NEVER


def test_the_secrets_of_the_stack_are_closed() -> None:
    """What the stack around the server keeps secret is never a signing secret.

    The database password of the delivered stack reaches the server's
    container under the product's prefix (the start script builds the
    connection address from it), the certificate settings of the mail
    transport are read by the server itself.
    """

    assert {
        "PGPASSWORD",
        "POSTGRES_PASSWORD",
        "PROCWORKS_DB_PASSWORD",
        "BACKUP_PASSPHRASE",
    } <= _SECRET_REF_NEVER
    assert {"PROCWORKS_SMTP_CA_FILE", "PROCWORKS_SMTP_TLS_INSECURE"} <= _SERVER_SETTINGS


def test_the_set_cannot_vouch_for_itself() -> None:
    """The collector does not read the names out of the set under test."""

    source = (
        "_SERVER_SETTINGS = frozenset({'PROCWORKS_ONLY_IN_THE_SET'})\n"
        "_SECRET_REF_NEVER = frozenset({'PROCWORKS_NEVER_READ'})\n"
        "other = 'PROCWORKS_READ'\n"
    )
    kept = _without_the_set_itself(ast.parse(source))

    literals = {n.value for n in ast.walk(kept) if isinstance(n, ast.Constant)}
    assert literals == {"PROCWORKS_READ"}
