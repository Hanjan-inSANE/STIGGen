"""Local, nonexecuting Bash syntax validation for generated commands."""

import os
import pathlib
import shutil
import subprocess


def bash_path() -> str:
    configured = os.environ.get("STIGER_BASH_PARSER")
    if configured:
        path = pathlib.Path(configured)
        if not path.is_file():
            raise RuntimeError("STIGER_BASH_PARSER does not name a file")
        return str(path)
    if os.name == "nt":
        for path in (pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe",):
            if path.is_file():
                return str(path)
        raise RuntimeError("Git Bash is required for offline syntax checking; set STIGER_BASH_PARSER")
    path = shutil.which("bash")
    if not path:
        raise RuntimeError("Bash is required for offline syntax checking")
    return path


def check_bash(commands: list[str], *, parser: str | None = None) -> dict:
    """Parse exactly the ordered command text with `bash -n`; never run it."""
    if not commands or any(not isinstance(c, str) or not c.strip() for c in commands):
        return {"ok": False, "error": "commands must be nonempty text"}
    source = "\n".join(commands) + "\n"
    try:
        result = subprocess.run([parser or bash_path(), "--noprofile", "--norc", "-n"],
                                input=source, capture_output=True, text=True, timeout=20,
                                check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Bash syntax parser timed out") from None
    return {"ok": result.returncode == 0,
            "error": result.stderr.strip() if result.returncode else ""}
