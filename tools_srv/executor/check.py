"""ADM-10(a)/EX-05: Standalone target connection check. Connect and close using Executor's SSH connector, without executing commands, just like status().
Only Executor code accesses the target (ARCH section 8). Password/key path is supplied only through STIGGEN_TARGET_SECRET (ADM-01).
    STIGGEN_TARGET_SECRET=<secret> python -m tools_srv.executor.check --target-host <host> --target-port <port> --target-user <user>
Output: one JSON line on stdout, {connected, error|null}."""
import argparse
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # Import tools_srv.* when running with python -m.
    sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    """ADM-10(a)/EX-05: Attempt connection and emit one JSON line. Exit 0 if connected, otherwise 1."""
    from tools_srv.executor.server import SECRET_ENV, target_config_from
    from tools_srv.executor.ssh import SshTarget, TargetConnectionError

    p = argparse.ArgumentParser(prog="executor-check")
    p.add_argument("--target-host", required=True)
    p.add_argument("--target-port", type=int, default=22)
    p.add_argument("--target-user", required=True)
    a = p.parse_args(argv)
    secret = os.environ.get(SECRET_ENV, "")
    if not secret:
        print(json.dumps({"connected": False, "error": "password or key file path is required"}), flush=True)
        return 1
    target = SshTarget(target_config_from(a, secret))
    try:
        target.connect()
    except TargetConnectionError as exc:
        print(json.dumps({"connected": False, "error": str(exc)}), flush=True)
        return 1
    finally:
        target.close()
    print(json.dumps({"connected": True, "error": None}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
