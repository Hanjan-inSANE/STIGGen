"""EX-05, EX-06: SSH target connector ported from v1 target_connector.py. Returns raw observations (exit, stdout, stderr, seconds), without judgment or product knowledge.
Connection failure/session loss raises TargetConnectionError(ConnectionError); Executor records connection_failed. Credentials remain in memory only (ADM-01).
No target-state rollback (GLB-03)."""
import socket
import shlex
import threading
import time
from dataclasses import dataclass

import paramiko

# Paramiko/socket exceptions indicating session loss rather than a malfunctioning command.
_SESSION_ERRORS = (paramiko.SSHException, EOFError, OSError, socket.error)
KEEPALIVE_S = 15  # EX-06 (revision 30): Send a keepalive packet every 15 seconds.


class TargetConnectionError(ConnectionError):
    """EX-05: SSH connection failure or session loss during a job."""


@dataclass
class TargetConfig:
    """ADM-01: Target System connection details passed to Executor; either password or key_path."""
    host: str
    username: str
    port: int = 22
    password: str | None = None
    key_path: str | None = None
    sudo_password: str | None = None
    connect_timeout_s: float = 30.0


class SshTarget:
    """EX-06: connect() / run(command_text) -> {exit, stdout, stderr, seconds} / abort() / close(). Executor enforces timeouts and aborts the channel on expiry."""

    def __init__(self, config: TargetConfig):
        """EX-06: Open the session on the first connect()."""
        self.config = config
        self._client: paramiko.SSHClient | None = None
        self._channel = None
        self._lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._abort_event = None
        self._connected_once = False
        self._last_command_sent = False
        self._reboot_disconnect_seen = False

    def _alive(self) -> bool:
        transport = self._client.get_transport() if self._client else None
        return bool(transport and transport.is_active())

    def _open(self) -> paramiko.SSHClient:
        cfg = self.config
        if not (cfg.password or cfg.key_path):
            raise TargetConnectionError("an SSH authentication method (password or key_path) is required")
        auth = {"password": cfg.password} if cfg.password else {"key_filename": cfg.key_path}
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(hostname=cfg.host, port=cfg.port, username=cfg.username, timeout=cfg.connect_timeout_s,
                           banner_timeout=cfg.connect_timeout_s, auth_timeout=cfg.connect_timeout_s, **auth)
        except (paramiko.AuthenticationException, *_SESSION_ERRORS) as exc:
            client.close()
            raise TargetConnectionError(f"SSH connection to {cfg.host}:{cfg.port} failed: {type(exc).__name__}: {exc}") from exc
        client.get_transport().set_keepalive(KEEPALIVE_S)
        return client

    def connect(self) -> None:
        """EX-05: Open once per Executor lifetime; report a lost session to Admin instead of silently reconnecting."""
        with self._lock:
            if self._alive():
                return
            if self._connected_once:
                raise TargetConnectionError("SSH session was lost after the target connected")
            self.close()
            self._client = self._open()
            self._connected_once = True

    def run(self, command_text: str) -> dict:
        """EX-06: Execute one command and return raw observations. Session loss raises TargetConnectionError (revision 30): bound channel-opening time;
        a channel closed without an exit code while SSH is dead indicates session loss, not a command result. A live connection without an exit code
        means timeout triggered abort() (exit None)."""
        return self._run(command_text)

    def run_script(self, script: str) -> dict:
        """Send a complete shell script over one SSH channel via stdin."""
        return self._run("bash -s", script)

    def _run(self, command_text: str, input_text: str | None = None) -> dict:
        if not self._alive():
            raise TargetConnectionError("SSH session is not connected")
        self._last_command_sent = False
        transport = self._client.get_transport()
        t0 = time.monotonic()
        channel = None
        aborted = threading.Event()
        with self._command_lock:
            self._abort_event = aborted
        try:
            channel = transport.open_session(timeout=self.config.connect_timeout_s)
            with self._command_lock:
                if aborted.is_set():
                    return {"exit": None, "stdout": "", "stderr": "", "seconds": time.monotonic() - t0, "timed_out": True}
                self._channel = channel
            channel.exec_command(command_text)
            self._last_command_sent = True
            sender = None
            send_errors = []
            if input_text is not None:
                def send_input():
                    try:
                        channel.sendall(input_text.encode("utf-8"))
                        channel.shutdown_write()
                    except _SESSION_ERRORS as exc:
                        send_errors.append(exc)

                sender = threading.Thread(target=send_input, daemon=True)
                sender.start()
            # Drain both streams before waiting for exit: either stream can fill
            # the SSH receive window and prevent the remote command from exiting.
            out_parts, err_parts = [], []
            while True:
                received = False
                if channel.recv_ready():
                    out_parts.append(channel.recv(65536))
                    received = True
                if channel.recv_stderr_ready():
                    err_parts.append(channel.recv_stderr(65536))
                    received = True
                if received:
                    continue
                if send_errors:
                    raise TargetConnectionError(f"SSH script upload failed: {send_errors[0]}")
                if channel.closed or (channel.eof_received and channel.exit_status_ready()):
                    break
                if not transport.is_active():
                    raise TargetConnectionError("SSH session lost while the command was running")
                time.sleep(0.01)
            exit_code = channel.recv_exit_status() if channel.exit_status_ready() else None
            # Paramiko returns -1 when a closed channel has no exit-status message.
            if exit_code == -1:
                exit_code = None
            if exit_code is None and not transport.is_active():
                raise TargetConnectionError("SSH session lost while the command was running")
            if sender is not None:
                sender.join(timeout=1)
                if sender.is_alive() or send_errors:
                    raise TargetConnectionError("SSH script upload did not finish")
            out = b"".join(out_parts).decode("utf-8", errors="replace")
            err = b"".join(err_parts).decode("utf-8", errors="replace")
        except _SESSION_ERRORS as exc:
            raise TargetConnectionError(f"SSH session lost: {type(exc).__name__}: {exc}") from exc
        finally:
            if channel is not None:
                channel.close()
            with self._command_lock:
                if self._channel is channel:  # Do not clear another command's channel.
                    self._channel = None
                if self._abort_event is aborted:
                    self._abort_event = None
        return {"exit": exit_code, "stdout": out, "stderr": err, "seconds": time.monotonic() - t0}

    def run_reboot(self, command_text: str, *, disconnect_timeout_s: float = 30.0,
                   reconnect_timeout_s: float = 300.0, stable_s: float = 10.0) -> dict:
        """EX-05: Require a dropped old session and a stable replacement after reboot."""
        started = time.monotonic()
        self._reboot_disconnect_seen = False
        try:
            result = self.run(command_text)
        except TargetConnectionError:
            if not self._last_command_sent:
                raise
            result = {"exit": None, "stdout": "", "stderr": "", "seconds": time.monotonic() - started}
        if result.get("exit") not in (0, None):
            return result
        deadline = time.monotonic() + disconnect_timeout_s
        while time.monotonic() < deadline:
            try:
                self.verify_alive()
            except TargetConnectionError:
                self._reboot_disconnect_seen = True
                break
            time.sleep(0.5)
        else:
            raise TargetConnectionError("reboot command returned but the SSH session did not disconnect")
        self.close()
        deadline = time.monotonic() + reconnect_timeout_s
        last_error = None
        while time.monotonic() < deadline:
            try:
                self._client = self._open()
                self.verify_alive()
                # A guest can briefly accept SSH before its delayed reboot begins.
                # Keep proving that the replacement session opens new channels.
                stable_until = time.monotonic() + stable_s
                while time.monotonic() < stable_until:
                    time.sleep(min(0.5, max(0.0, stable_until - time.monotonic())))
                    self.verify_alive()
                return dict(result, seconds=time.monotonic() - started, reboot_reconnected=True)
            except TargetConnectionError as exc:
                last_error = exc
                self.close()
                time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
        raise TargetConnectionError(f"target did not reconnect after reboot: {last_error}")

    def verify_alive(self) -> None:
        """Prove that the existing SSH session can execute a noninteractive command.

        Opening a channel alone can succeed after a shell startup change has made
        every remote command fail. Keep this probe separate from the job channel.
        """
        transport = self._client.get_transport() if self._client else None
        if not (transport and transport.is_active()):
            raise TargetConnectionError("SSH session is not connected")
        marker = "__stiger_ssh_exec_probe__"
        timeout = max(1.0, self.config.connect_timeout_s)
        deadline = time.monotonic() + timeout
        channel = None
        try:
            channel = transport.open_session(timeout=timeout)
            channel.exec_command(f"printf '%s\\n' {marker}")
            output = bytearray()
            while True:
                if channel.recv_ready():
                    output.extend(channel.recv(4096))
                    if len(output) > 16384:
                        raise TargetConnectionError("SSH command probe produced excessive output")
                if channel.recv_stderr_ready():
                    channel.recv_stderr(4096)
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if not transport.is_active():
                    raise TargetConnectionError("SSH session was lost during the command probe")
                if time.monotonic() >= deadline:
                    raise TargetConnectionError("SSH command probe timed out")
                time.sleep(0.01)
            status = channel.recv_exit_status()
            if status != 0 or marker.encode() not in output:
                raise TargetConnectionError(f"SSH remote command execution failed (exit status {status})")
        except TargetConnectionError:
            raise
        except _SESSION_ERRORS as exc:
            raise TargetConnectionError(f"SSH session lost: {type(exc).__name__}: {exc}") from exc
        finally:
            if channel is not None:
                channel.close()

    def abort(self) -> None:
        """EX-06: Close the timed-out command's channel while keeping the session."""
        with self._command_lock:
            if self._abort_event is not None:
                self._abort_event.set()
            if self._channel is not None:
                self._channel.close()

    def close(self) -> None:
        """EX-05: Close the session."""
        if self._client is not None:
            self._client.close()
            self._client = None


class FreshSshTarget:
    """A new authenticated SSH connection for every command and health probe."""

    def __init__(self, config: TargetConfig):
        if not config.key_path or config.password:
            raise ValueError("workflow 6 requires SSH private-key authentication")
        self.config = config
        self._active: SshTarget | None = None
        self._lock = threading.Lock()

    def _with_connection(self, operation):
        target = SshTarget(self.config)
        with self._lock:
            self._active = target
        try:
            target.connect()
            return operation(target)
        finally:
            target.close()
            with self._lock:
                if self._active is target:
                    self._active = None

    def connect(self) -> None:
        self.verify_alive()

    def verify_alive(self) -> None:
        result = self.run("true")
        if result.get("exit") != 0:
            raise TargetConnectionError("SSH connected but sudo authentication failed")

    def run(self, command_text: str) -> dict:
        def execute(target):
            no_password = target._run("sudo -n true").get("exit") == 0
            if no_password:
                return target._run("sudo -n -- /bin/bash -c " + shlex.quote(command_text))
            if not self.config.sudo_password:
                raise TargetConnectionError("sudo requires a password but none was supplied")
            wrapped = "sudo -S -k -p '' -- /bin/bash -c " + shlex.quote(command_text)
            return target._run(wrapped, self.config.sudo_password + "\n")
        return self._with_connection(execute)

    def run_script(self, script: str) -> dict:
        def execute(target):
            no_password = target._run("sudo -n true").get("exit") == 0
            if no_password:
                return target._run("sudo -n -- /bin/bash -s", script)
            if not self.config.sudo_password:
                raise TargetConnectionError("sudo requires a password but none was supplied")
            return target._run("sudo -S -k -p '' -- /bin/bash -s",
                               self.config.sudo_password + "\n" + script)
        return self._with_connection(execute)

    def abort(self) -> None:
        with self._lock:
            target = self._active
        if target is not None:
            target.abort()

    def close(self) -> None:
        with self._lock:
            target = self._active
        if target is not None:
            target.close()

