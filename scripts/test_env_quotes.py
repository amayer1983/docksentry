#!/usr/bin/env python3
"""Quotes around an environment value are taken off, and only a matching pair.

Compose passes `BOT_TOKEN="abc"` through with the quotes in it (#30,
@LeeNX), and docs/configuration.md says Docksentry strips them. Nothing
held that: with `_strip_quotes` reduced to `return value` (rolled back by
hand on 974813e) every procedure stayed green. This reads the values
through the real path, `Config.from_env`, and through the helper.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import config as cfg  # noqa: E402


def main():
    checks = {}
    s = cfg._strip_quotes

    checks["double quotes around a value come off"] = s('"abc"') == "abc"
    checks["single quotes come off"] = s("'abc'") == "abc"
    checks["a mismatched pair stays"] = (
        s("\"abc'") == "\"abc'" and s("'abc\"") == "'abc\"")
    checks["only the outer pair goes, an inner quote is part of a password"] = (
        s('"a"b"') == 'a"b' and s("p\"ss") == "p\"ss")
    checks["a quote at one end only stays"] = (
        s('"abc') == '"abc' and s('abc"') == 'abc"')
    checks["a lone quote stays, an empty pair gives an empty value"] = (
        s('"') == '"' and s('""') == "")
    checks["whitespace outside the quotes is left alone"] = (
        s(' "abc" ') == ' "abc" ')
    checks["an empty value passes through"] = s("") == ""

    keep = {k: os.environ.get(k) for k in ("BOT_TOKEN", "CHAT_ID", "WEB_PORT")}
    try:
        os.environ["BOT_TOKEN"] = '"123:abc"'
        os.environ["CHAT_ID"] = "'42'"
        os.environ["WEB_PORT"] = '"9090"'
        c = cfg.Config.from_env()
        checks["from_env: a quoted token is read without the quotes"] = (
            c.bot_token == "123:abc")
        checks["…and a single-quoted chat id"] = c.chat_id == "42"
        checks["…and a quoted number still parses as a number"] = (
            c.web_port == 9090)
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
