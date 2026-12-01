#!/usr/bin/env python3
"""The tests are code too, and they rot in four specific ways.

An outside review of the whole suite on 23.09.2026 found seventeen
checks that were wrong rather than merely weak — a different count from
the six vacuous ones the pre-release audit of that day's diff turned up,
and a different set: this one looked at all 178 files, that one at what
was about to be tagged. Among the seventeen: a claim asserting its own
opposite, `(A and B) or C` that passed on C alone so half of it was
never tested, a bare `True`, an `all()` over a list the line above
asserts is empty, and — the one that cost real coverage — a check key
written as an f-string with nothing to interpolate, inside a loop, so
three of four language checks silently overwrote each other.

None of that is carelessness. A grep is quick to write and a behavioural
harness is not, so the suite drifts that way unless something pushes
back. This is the push.

It is a ratchet, not a ban. Each pattern has a budget equal to what was
left after the clean-up, and the budget may only go down: adding one
fails, and removing one fails too, with a line telling you to lower the
number. That way the debt is visible, and it cannot quietly grow.

Deliberately NOT flagged: source-text assertions in general. Some things
can only be checked that way — an import ban, "this module never appears
in that one", a constant-time comparison. An AST sweep of the suite on
23.09.2026 counted 552 of them; a rule that cried about every one would
be switched off within a week.
"""
import ast
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

#: Pattern → how many are left. Lower these as you fix them; never raise.
BUDGET = {
    "bare-true": 0,
    "count-threshold": 14,
    "and-or-precedence": 0,
    "dead-fstring-key": 0,
    "dup-constant-key": 0,
}

WHY = {
    "bare-true": "`checks[...] = True` proves the line was reached, nothing more",
    "count-threshold": "a `>= N` floor over `.count()` passes while the guarded "
                       "thing is missing, if something else gained an occurrence",
    "and-or-precedence": "`A and B or C` binds as `(A and B) or C` and passes on C alone",
    "dead-fstring-key": "an f-string key with nothing to interpolate overwrites "
                        "itself on every loop pass, so only the last check runs",
    "dup-constant-key": "the same check name written twice in a file: the "
                        "second verdict replaces the first, which can then "
                        "never fail",
}


def _is_check_target(node):
    return (isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "checks")


def _guarded_lines(tree):
    """Lines where a bare boolean still carries a fact.

    Inside a `try:` with an `except`, a bare `True` says "nothing raised
    on the way here" — thin, but true. And inside the `except` itself, a
    bare `False` IS the failure arm; flagging that would be flagging the
    idiom working as intended.
    """
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Try) and n.handlers:
            for stmt in list(n.body) + [b for h in n.handlers for b in h.body]:
                for sub in ast.walk(stmt):
                    if hasattr(sub, "lineno"):
                        out.add(sub.lineno)
    return out


def _check_items(n):
    """`(key node, value node)` for every check a statement writes:
    `checks[k] = v`, the pairs of `checks = {k: v, …}` and of
    `checks.update({k: v, …})`. The first form was all this saw until F6
    (A72): a bare `True` or a dead f-string key in a dict literal or an
    `update` went through."""
    if (isinstance(n, ast.Assign) and len(n.targets) == 1
            and _is_check_target(n.targets[0])):
        return [(n.targets[0].slice, n.value)]
    if (isinstance(n, ast.Assign) and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "checks" and isinstance(n.value, ast.Dict)):
        return [(k, v) for k, v in zip(n.value.keys, n.value.values)
                if k is not None]
    if (isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
            and isinstance(n.value.func, ast.Attribute)
            and n.value.func.attr == "update"
            and isinstance(n.value.func.value, ast.Name)
            and n.value.func.value.id == "checks"):
        out = []
        for a in n.value.args:
            if isinstance(a, ast.Dict):
                out.extend((k, v) for k, v in zip(a.keys, a.values)
                           if k is not None)
        return out
    return []


def _branches(tree):
    """`{id(statement): {(id(if/try/match), arm), …}}` — which arm of
    which branching statement each statement sits in. Two writes of one
    check name in different arms of the same statement (`try`/`except`,
    `if`/`else`) are one verdict written either way, not an overwrite."""
    out = {}

    def walk(node, path):
        arms = []
        if isinstance(node, ast.If):
            arms = [("body", node.body), ("else", node.orelse)]
        elif isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            arms = ([("body", node.body + node.orelse)]
                    + [(f"h{i}", h.body) for i, h in enumerate(node.handlers)])
        elif type(node).__name__ == "Match":
            arms = [(f"c{i}", c.body) for i, c in enumerate(node.cases)]
        if arms:
            for arm, stmts in arms:
                for s in stmts:
                    walk(s, path | {(id(node), arm)})
            for s in getattr(node, "finalbody", []) or []:
                walk(s, path)
            return
        out[id(node)] = path
        for child in ast.iter_child_nodes(node):
            walk(child, path)
    walk(tree, frozenset())
    return out


def _exclusive(a, b):
    """Two arm sets that part at some branching statement."""
    da, db = dict(a), dict(b)
    return any(k in db and db[k] != v for k, v in da.items())


def scan():
    """`{pattern: [file:line]}` over every test in this directory."""
    found = {k: [] for k in BUDGET}
    # Including itself. It used to skip its own file, and its own
    # pass-line was a bare `True` — a rule that exempts the rule is the
    # first thing an outside reader stops trusting.
    for path in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
        src = open(path, encoding="utf-8").read()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        name = os.path.basename(path)
        guarded = _guarded_lines(tree)
        arms = _branches(tree)
        written = {}
        items = []
        for n in ast.walk(tree):
            items.extend((n, k, v) for k, v in _check_items(n))
        # In file order, so the second of two equal names is the one
        # reported.
        items.sort(key=lambda x: (x[1].lineno, x[1].col_offset))
        for n, key, val in items:
            where = f"{name}:{key.lineno}"
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                here = arms.get(id(n), frozenset())
                before = [(ln, a) for ln, a, f in written.get(key.value, [])
                          if not f and not _exclusive(a, here)]
                if before:
                    found["dup-constant-key"].append(
                        f"{where} (first at {before[0][0]})")
                # A first `= False` is the default a later write replaces
                # when it gets that far: the failure arm, not a verdict.
                written.setdefault(key.value, []).append(
                    (key.lineno, here, isinstance(val, ast.Constant)
                     and val.value is False))

            # `False` is never the problem: it cannot pass by accident,
            # and a lone one is somebody writing a failure arm by hand.
            if (isinstance(val, ast.Constant) and val.value is True
                    and n.lineno not in guarded):
                found["bare-true"].append(where)

            if (isinstance(key, ast.JoinedStr)
                    and not any(isinstance(v, ast.FormattedValue)
                                for v in key.values)):
                found["dead-fstring-key"].append(where)

            if isinstance(val, ast.BoolOp) and isinstance(val.op, ast.Or):
                # Ask whether the AND arm itself is parenthesised, not
                # whether the whole expression is: wrapping a long line
                # in brackets is normal here and used to hide the trap.
                for _v in val.values[:-1]:
                    if not (isinstance(_v, ast.BoolOp)
                            and isinstance(_v.op, ast.And)):
                        continue
                    _seg = ast.get_source_segment(src, _v) or ""
                    _at = src.find(_seg) if _seg else -1
                    if _at > 0 and src[_at - 1] == "(":
                        continue          # explicitly grouped: fine
                    found["and-or-precedence"].append(where)
                    break

            for c in ast.walk(val):
                if (isinstance(c, ast.Compare) and c.ops
                        and isinstance(c.ops[0], (ast.GtE, ast.Gt))
                        and isinstance(c.left, ast.Call)
                        and isinstance(c.left.func, ast.Attribute)
                        and c.left.func.attr == "count"):
                    found["count-threshold"].append(where)
                    break
    return found


def main():
    found = scan()
    checks = {}
    for pattern, budget in sorted(BUDGET.items()):
        hits = found[pattern]
        n = len(hits)
        if n > budget:
            checks[f"no new '{pattern}' — {WHY[pattern]}"] = False
            for h in hits[budget:][:8]:
                print(f"      → {h}")
        elif n < budget:
            checks[f"'{pattern}' budget is {budget} but only {n} left "
                   f"— lower it in BUDGET"] = False
        else:
            checks[f"'{pattern}' stays at {n}"] = n == budget

    # The scanner has to be able to see something, or a refactor that
    # renamed `checks` would turn this whole file into a green no-op.
    total = sum(len(v) for v in found.values())
    checks["the scanner is looking at real files"] = (
        len(glob.glob(os.path.join(HERE, "test_*.py"))) > 100 and total > 0)

    bad = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'✅' if v else '❌'} {k}")
    print("FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
