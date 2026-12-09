"""Verify the reviewed budget-ledger-only delta from a previously frozen pilot."""

import ast
from hashlib import sha256
import subprocess


ACCOUNTING = {
    "m1_probe.py": ("reserve_probe", "d11890da794157e90b241dfe6ae7c4fdca4e643b76dc7646063503bb3227a192"),
    "m3_bailian.py": ("ledger_total", "88d718204aa100c4792dd935e7d1f534ff0ec60c1c0c76d413cbb6cc947d2285"),
}


def outside_function(source, name):
    tree = ast.parse(source)
    matching = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(matching) != 1:
        raise ValueError("Missing reviewed accounting function.")
    matching[0].body = [ast.Pass()]
    return ast.dump(tree, include_attributes=False)


def verify_sources(root, frozen, actual):
    changes = {}
    for name, expected in frozen["contract"]["sources"].items():
        if actual.get(name) == expected:
            continue
        if name not in ACCOUNTING or actual.get(name) != ACCOUNTING[name][1]:
            raise ValueError(f"Source differs from the accepted pilot: {name}")
        old = subprocess.check_output(["git", "-C", str(root), "show", f"{frozen['commit']}:scripts/{name}"])
        current = (root / "scripts" / name).read_bytes()
        function = ACCOUNTING[name][0]
        if (
            sha256(old).hexdigest() != expected
            or sha256(current).hexdigest() != actual[name]
            or outside_function(old, function) != outside_function(current, function)
        ):
            raise ValueError("The frozen pilot and reviewed accounting patch are incompatible.")
        changes[name] = {"function": function, "pilot_sha256": expected, "study_sha256": actual[name]}
    return changes
