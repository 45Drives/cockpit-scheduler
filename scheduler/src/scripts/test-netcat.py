import re
import subprocess
import argparse
import time

# Matches the replication task: it cannot answer a password prompt either.
SSH_OPTS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new']
_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")


def test_netcat(user, target, port):
    try:
        user = str(user or "").strip()
        target = str(target or "").strip()
        port_int = int(port)
        if not _SAFE_USER_RE.fullmatch(user) or user.startswith("-"):
            print(f"Invalid SSH user: {user!r}")
            return False
        if not _SAFE_HOST_RE.fullmatch(target) or target.startswith("-"):
            print(f"Invalid target host: {target!r}")
            return False
        if not (1 <= port_int <= 65535):
            print(f"Invalid port: {port_int}")
            return False

        # Start a single-connection Netcat listener remotely and print its exact PID
        # so teardown kills only the listener we started (never arbitrary services on `port`).
        listen_cmd = f'sh -c "nohup nc -l {port_int} </dev/null >/dev/null 2>&1 & echo \\$!"'
        ssh_cmd_listener = ['ssh', *SSH_OPTS, '--', f'{user}@{target}', listen_cmd]

        print(f"Starting SSH listener command: {' '.join(ssh_cmd_listener)}")
        listener = subprocess.run(
            ssh_cmd_listener, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=20,
        )
        if listener.returncode != 0:
            print(f"SSH_FAILED: {listener.stderr.strip()}")
            return False

        remote_pid = listener.stdout.strip().splitlines()[-1].strip() if listener.stdout.strip() else ""

        # Allow listener to start
        time.sleep(3)

        try:
            # Test port connection
            test_cmd = ['nc', '-zv', '--', target, str(port_int)]
            process_test = subprocess.run(
                test_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=15,
            )
        finally:
            # Kill only the specific listener PID we started
            if remote_pid.isdigit():
                kill_cmd = ['ssh', *SSH_OPTS, '--', f'{user}@{target}', f'kill {remote_pid} 2>/dev/null || true']
                subprocess.run(kill_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)

        if process_test.returncode != 0:
            print(process_test.stderr.strip())
            return False
        else:
            print(process_test.stderr.strip())
            return True

    except Exception as e:
        print(f"Unexpected error: {str(e)}")
        return False

def main():
    parser = argparse.ArgumentParser(description='Test netcat connectivity')
    parser.add_argument('user', type=str, help='SSH user')
    parser.add_argument('ncTarget', type=str, help='Target hostname or IP address')
    parser.add_argument('port', type=int, help='Port to connect to')

    args = parser.parse_args()

    result = test_netcat(args.user, args.ncTarget, args.port)
    print(f"Netcat test result: {result}")

if __name__ == "__main__":
    main()
