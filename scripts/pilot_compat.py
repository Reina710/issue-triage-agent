"""Verify narrowly reviewed bookkeeping and output-only deltas from a frozen pilot."""

import ast
from hashlib import sha256
import subprocess


REVIEWED = {
    "m1_probe.py": ("reserve_probe", "d11890da794157e90b241dfe6ae7c4fdca4e643b76dc7646063503bb3227a192"),
    "m3_bailian.py": ("ledger_total", "88d718204aa100c4792dd935e7d1f534ff0ec60c1c0c76d413cbb6cc947d2285"),
    "m3_agent.py": ("check_finish", "2581d5e9059d03075ca982d2bd1e4c931b7362350d4700ddef545edaa2194df7"),
    "m3_pilot.py": ("main", "f6af7b4ab465008dc5b9dc21d0f8ca353064aa47ab2f16cf536017ff6f335861"),
}
DELIVERY_SHA256 = "cc095eda5642ea5263bbb6ff8c8c297fa13456ea3f40a1eaf5f8f15a976c40cc"


def outside_function(source, name):
    tree = ast.parse(source)
    matching = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(matching) != 1:
        raise ValueError("Missing reviewed pilot-compatibility function.")
    matching[0].body = [ast.Pass()]
    return ast.dump(tree, include_attributes=False)


def verify_sources(root, frozen, actual):
    changes = {}
    for name, expected in frozen["contract"]["sources"].items():
        if actual.get(name) == expected:
            continue
        if name not in REVIEWED or actual.get(name) != REVIEWED[name][1]:
            raise ValueError(f"Source differs from the accepted pilot: {name}")
        if name in {"m3_agent.py", "m3_pilot.py"} and actual.get("delivery.py") != DELIVERY_SHA256:
            raise ValueError("The delivered-reference implementation differs from its reviewed source.")
        old = subprocess.check_output(["git", "-C", str(root), "show", f"{frozen['commit']}:scripts/{name}"])
        current = (root / "scripts" / name).read_bytes()
        function = REVIEWED[name][0]
        if (
            sha256(old).hexdigest() != expected
            or sha256(current).hexdigest() != actual[name]
            or outside_function(old, function) != outside_function(current, function)
        ):
            raise ValueError("The frozen pilot and reviewed compatibility patch differ.")
        changes[name] = {"function": function, "pilot_sha256": expected, "study_sha256": actual[name]}
    return changes
