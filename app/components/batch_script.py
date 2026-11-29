"""Deterministically assemble finalized Fix commands for a single end-of-run apply."""

import re
import shlex

from app.components.batch_syntax import check_bash


_PLACEHOLDER = re.compile(r"<([A-Za-z_][A-Za-z0-9_-]*)>")


def _concrete(text: str, bindings: list[dict]) -> str:
    values = {item["placeholder"].removeprefix("<").removesuffix(">"): item["value"]
              for item in bindings}
    missing = set(_PLACEHOLDER.findall(text)) - values.keys()
    if missing:
        raise ValueError("Fix has unresolved placeholders: " + ", ".join(sorted(missing)))
    return _PLACEHOLDER.sub(lambda match: values[match.group(1)], text)


def _deferred(text: str):
    """Defer only standalone restart/reboot commands; complex shell stays in place."""
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    if words[:1] == ["sudo"]:
        words = words[1:]
    if len(words) == 1 and words[0].rsplit("/", 1)[-1] == "reboot":
        return ("reboot", "reboot")
    if len(words) == 3 and words[1] == "restart":
        return ("restart", words[2])
    if len(words) == 3 and words[2] == "restart":
        return ("restart", words[1])
    return None


def assemble(records: list[dict], order: dict[str, int], live: set[str]) -> str:
    """Include finalized, nonremoved candidates in SRG order, with deferred restarts last."""
    body, restarts, reboot = ["#!/bin/bash", "set -e"], [], None
    chosen = sorted((rec for rec in records if rec.get("candidate") in live
                     and rec.get("rule") in order),
                    key=lambda rec: (order[rec["rule"]],
                                     int(rec["candidate"].rsplit("c", 1)[-1])))
    for rec in chosen:
        content = rec["content"]
        fixes = content["final_commands"]["fix"]
        if fixes == ["USER NEEDS TO FILL IN"]:
            continue
        bindings = (content.get("target_state") or {}).get("placeholder_bindings") or []
        for original in fixes:
            text = _concrete(original, bindings)
            deferred = _deferred(text)
            if deferred is None:
                body.append(text)
            elif deferred[0] == "reboot":
                reboot = text
            elif deferred[0] == "restart" and deferred[1] not in {item[0] for item in restarts}:
                restarts.append((deferred[1], text))
    body.extend(text for _, text in restarts)
    if reboot:
        body.append(reboot)
    if len(body) == 2:
        return ""  # No executable Fix was finalized.
    script = "\n".join(body) + "\n"
    parsed = check_bash([script])
    if not parsed["ok"]:
        raise ValueError("Final script failed Bash syntax parsing: " + parsed["error"])
    return script
