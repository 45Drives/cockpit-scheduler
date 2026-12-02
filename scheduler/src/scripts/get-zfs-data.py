import re
import shlex
import subprocess
import json
import argparse

_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
_SAFE_DATASET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,254}$")


def _validate_ssh_target(user, host, port):
    user = str(user or "root").strip()
    host = str(host or "").strip()
    port_str = str(port if port is not None else "22").strip()
    if not _SAFE_USER_RE.fullmatch(user) or user.startswith("-"):
        raise ValueError(f"Invalid SSH user: {user!r}")
    if not _SAFE_HOST_RE.fullmatch(host) or host.startswith("-"):
        raise ValueError(f"Invalid SSH host: {host!r}")
    if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
        raise ValueError(f"Invalid SSH port: {port_str!r}")
    return user, host, port_str


def _validate_pool_or_dataset(pool):
    pool = str(pool or "").strip()
    if not _SAFE_DATASET_RE.fullmatch(pool) or pool.startswith("-") or ".." in pool:
        raise ValueError(f"Invalid ZFS pool/dataset name: {pool!r}")
    return pool


def get_local_zfs_pools():
    try:
        result = subprocess.run(['zpool', 'list', '-H', '-o', 'name'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, check=True)
        pools = result.stdout.strip().split('\n')
        return {"success": True, "data": pools, "error": None}
    except subprocess.CalledProcessError as e:
        print(f"Error {e}")
        return {"success": False, "data": [], "error": str(e)}

def get_remote_zfs_pools(host, port=22, user='root'):
    try:
        user, host, port_str = _validate_ssh_target(user, host, port)
        ssh_cmd = ['ssh',
            '-o', 'ConnectTimeout=10',
            '-o', 'BatchMode=yes',
            '-o', 'StrictHostKeyChecking=accept-new']
        if port_str != '22':
            ssh_cmd.extend(['-p', port_str])
        ssh_cmd.extend(['--', f"{user}@{host}", 'zpool list -H -o name'])
        
        result = subprocess.check_output(ssh_cmd, stderr=subprocess.STDOUT, universal_newlines=True, timeout=20)
        pools = result.strip().split('\n')
        return {"success": True, "data": pools, "error": None}
    except ValueError as e:
        return {"success": False, "data": [], "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"success": False, "data": [], "error": f"Connection to {host} timed out after 10 seconds"}
    except subprocess.CalledProcessError as e:
        return {"success": False, "data": [], "error": str(e.output).strip() if e.output else str(e)}

def get_remote_zfs_pools_netcat(host, port=22):
    try:
        _, host, port_str = _validate_ssh_target('root', host, port)
        command = "zpool list -H -o name\n"  # Note: The newline character ensures the command is sent properly

        # Netcat command
        nc_cmd = ['nc', '--', host, port_str]
        
        process = subprocess.Popen(nc_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

        stdout, stderr = process.communicate(command)

        # Check for errors
        if process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, ' '.join(nc_cmd), output=stdout, stderr=stderr)

        # Process the result
        pools = stdout.strip().split('\n')
        return {"success": True, "data": pools, "error": None}
        
    except (ValueError, subprocess.CalledProcessError) as e:
        print(f"Error {e}")
        return {"success": False, "data": [], "error": str(e)}

def get_local_zfs_datasets(pool):
    try:
        pool = _validate_pool_or_dataset(pool)
        result = subprocess.run(['zfs', 'list', '-H', '-o', 'name', '-r', pool], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, check=True)
        datasets = result.stdout.strip().split('\n')
        return {"success": True, "data": datasets, "error": None}
    except (ValueError, subprocess.CalledProcessError) as e:
        print(f"Error {e}")
        return {"success": False, "data": [], "error": str(e)}

def get_remote_zfs_datasets(pool, host, port=22, user='root'):
    try:
        pool = _validate_pool_or_dataset(pool)
        user, host, port_str = _validate_ssh_target(user, host, port)
        ssh_cmd = ['ssh',
            '-o', 'ConnectTimeout=10',
            '-o', 'BatchMode=yes',
            '-o', 'StrictHostKeyChecking=accept-new']
        if port_str != '22':
            ssh_cmd.extend(['-p', port_str])
        remote_cmd = f"zfs list -H -o name -r {shlex.quote(pool)}"
        ssh_cmd.extend(['--', f"{user}@{host}", remote_cmd])
        
        result = subprocess.check_output(ssh_cmd, stderr=subprocess.STDOUT, universal_newlines=True, timeout=20)
        datasets = result.strip().split('\n')
        return {"success": True, "data": datasets, "error": None}
    except ValueError as e:
        return {"success": False, "data": [], "error": str(e)}
    except subprocess.TimeoutExpired:
        return {"success": False, "data": [], "error": f"Connection to {host} timed out after 10 seconds"}
    except subprocess.CalledProcessError as e:
        return {"success": False, "data": [], "error": str(e.output).strip() if e.output else str(e)}

def main():
    parser = argparse.ArgumentParser(description='Get Pools or Datasets from Local or Remote system')
    parser.add_argument('-t', '--type', type=str, choices=['pools', 'datasets'], required=True, help='Specify whether to get pools or datasets')
    parser.add_argument('-H', '--host', type=str, help='hostname of remote system')
    parser.add_argument('-p', '--port', type=str, default='22', help='port to connect via ssh (22 by default)')
    parser.add_argument('-u', '--user', type=str, default='root', help='user of remote system (root by default)')
    parser.add_argument('-P', '--pool', type=str, help='zfs pool to get datasets from (required if type is datasets)')

    args = parser.parse_args()
    
    if args.type == 'pools':
        if args.host:
            result = get_remote_zfs_pools(args.host, args.port, args.user)
        else:
            result = get_local_zfs_pools()
    elif args.type == 'datasets':
        if not args.pool:
            parser.error("the following arguments are required: -P/--pool")
        if args.host:
            result = get_remote_zfs_datasets(args.pool, args.host, args.port, args.user)
        else:
            result = get_local_zfs_datasets(args.pool)
    
    print(json.dumps(result))

if __name__ == "__main__":
    main()
