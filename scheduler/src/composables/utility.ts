// @ts-ignore
import get_zfs_data_script from "../scripts/get-zfs-data.py?raw";
// @ts-ignore
import test_ssh_script from "../scripts/test-ssh.py?raw";
// @ts-ignore
import test_netcat_script from '../scripts/test-netcat.py?raw'
//@ts-ignore
import list_ssh_ciphers_script from "../scripts/list-ssh-ciphers.py?raw";
//@ts-ignore
import task_file_creation_script from "../scripts/legacy-task-file-creation.py?raw";
//@ts-ignore
import remove_task_script from "../scripts/legacy-remove-task-files.py?raw";
//@ts-ignore
import run_task_script from "../scripts/legacy-run-task-now.py?raw";
//@ts-ignore
import ensure_ssh_script from "../scripts/ensure_passwordless_ssh.py?raw";
//@ts-ignore
import stop_task_script from "../scripts/legacy-stop-task-now.py?raw";
//@ts-ignore
import set_env_flag_script from "../scripts/legacy-set-env-flag.py?raw";

import { inject, InjectionKey, type Ref } from "vue";
import { NotFound } from "@45drives/houston-common-lib";
import { execCommand, execCommandWithStdin } from "../utils/commandGate";

const errorString = (e: any) => e?.message ?? String(e);

/**
 * Small helper to run a command via the shared command gate
 * and return decoded stdout plus the raw ExitedProcess.
 */
async function runCommand(
	argv: string[],
	opts: { superuser?: "try" | "require"; directory?: string } = { superuser: "try" }
): Promise<{ stdout: string; proc: any }> {
	const { stdout, proc } = await execCommand(argv, opts, /* failIfNonZero */ false);
	return { stdout, proc };
}


function safeParseJsonLoose(s: string) {
	try { return JSON.parse(s); } catch {
		const start = s.indexOf('{'); const end = s.lastIndexOf('}');
		if (start !== -1 && end !== -1 && end > start) {
			try { return JSON.parse(s.slice(start, end + 1)); } catch { }
		}
		return null;
	}
}

export function injectWithCheck<T>(
  key: InjectionKey<T>,
  errorMessage: string
): T {
  const injectedValue = inject(key)!;
  if (!injectedValue) {
	throw new Error(errorMessage);
  }
  return injectedValue;
}

/* Getting values from Parameter structure to display in table */
export function findValue(obj, targetKey, valueKey) {
  if (!obj || typeof obj !== "object") return null;

  // Directly check at the current level if this is the targetKey
  if (obj.key === targetKey) {
	// If looking for the same key as targetKey and it has a value, return it
	if (targetKey === valueKey && obj.value !== undefined) {
	  return obj.value;
	}
	// If there's a different valueKey to find, look for it among children
	let foundChild = obj.children?.find((child) => child.key === valueKey);
	if (foundChild && foundChild.value !== undefined) {
	  return foundChild.value;
	}
  }

  // If no value found at this level, and there are children, search them recursively
  if (Array.isArray(obj.children)) {
	for (let child of obj.children) {
	  const result = findValue(child, targetKey, valueKey);
	  if (result !== null) {
		// Ensure '0', 'false', or empty string are considered valid returns
		return result;
	  }
	}
  }

  return null; // If the search yields no results, return null
}

export async function getPoolData(host?, port?, user?) {
	try {
		const cmd = [
			"/usr/bin/env",
			"python3",
			"-c",
			get_zfs_data_script,
			"-t",
			"pools",
		];
		if (host) {
			cmd.push("--host", host);
		}
		if (port) {
			cmd.push("--port", port);
		}
		if (user) {
			cmd.push("--user", user);
		}

		const { stdout } = await runCommand(cmd, { superuser: "try" });

		try {
			const parsedResult = JSON.parse(stdout);
			if (parsedResult.success) {
				return parsedResult.data;
			} else if (parsedResult.error) {
				console.error("Script error:", parsedResult.error);
			} else {
				console.log("Script executed but no pools found.");
			}
		} catch {
			return [];
		}
	} catch (err) {
		console.error(err);
		return null;
	}
}

export async function getDatasetData(pool, host?, port?, user?) {
	try {
		const cmd = [
			"/usr/bin/env",
			"python3",
			"-c",
			get_zfs_data_script,
			"-t",
			"datasets",
			"--pool",
			pool,
		];

		if (host) {
			cmd.push("--host", host);
		}
		if (port) {
			cmd.push("--port", port);
		}
		if (user) {
			cmd.push("--user", user);
		}

		const { stdout } = await runCommand(cmd, { superuser: "try" });

		try {
			const parsedResult = JSON.parse(stdout);
			if (parsedResult.success) {
				return parsedResult.data;
			} else if (parsedResult.error) {
				console.error("Script error:", parsedResult.error);
			} else {
				console.log("Script executed but no datasets found.");
			}
		} catch {
			return [];
		}
	} catch (err) {
		console.error(err);
		return null;
	}
}

export async function testSSH(sshTarget) {
	try {
		const argv = ["/usr/bin/env", "python3", "-c", test_ssh_script, sshTarget];
		const { stdout } = await runCommand(argv, { superuser: "try" });

		return stdout.includes("True");
	} catch (err) {
		console.error(err);
		return false;
	}
}

export interface SshCipherAvailability {
	local: string[];
	remote: string[];
	remoteError: string;
}

/**
 * Query the ciphers this host's SSH client supports and, when a host is supplied,
 * the ciphers that host offers during key exchange.
 */
export async function getSshCiphers(
	host?: string,
	user?: string,
	port?: string | number
): Promise<SshCipherAvailability> {
	const empty: SshCipherAvailability = { local: [], remote: [], remoteError: "" };
	try {
		const argv = ["/usr/bin/env", "python3", "-c", list_ssh_ciphers_script];
		const trimmedHost = (host ?? "").trim();
		if (trimmedHost) {
			argv.push("--host", trimmedHost);
			argv.push("--user", (user ?? "root").trim() || "root");
			argv.push("--port", String(port || 22));
		}

		const { stdout } = await runCommand(argv, { superuser: "try" });
		const parsed = JSON.parse(stdout);
		return {
			local: Array.isArray(parsed.local) ? parsed.local : [],
			remote: Array.isArray(parsed.remote) ? parsed.remote : [],
			remoteError: typeof parsed.remoteError === "string" ? parsed.remoteError : "",
		};
	} catch (err) {
		console.error(err);
		return empty;
	}
}

export async function testNetcat(user, netcatHost, port): Promise<{ ok: boolean; sshError: boolean }> {
	try {
		console.log(`target: ${netcatHost}, port: ${port}`);

		const argv = [
			"/usr/bin/env",
			"python3",
			"-c",
			test_netcat_script,
			user,
			netcatHost,
			port,
		];

		const { stdout } = await runCommand(argv, { superuser: "try" });

		console.log("testNetcat output:", stdout);
		return { ok: stdout.includes("True"), sshError: stdout.includes("SSH_FAILED") };
	} catch (err) {
		console.error(err);
		return { ok: false, sshError: false };
	}
}

export async function executePythonScript(
	script: string,
	args: string[]
): Promise<string | false> {
	try {
		const argv = ["/usr/bin/env", "python3", "-c", script, ...args];
		const { stdout } = await runCommand(argv, { superuser: "try" });
		return stdout;
	} catch (err) {
		console.error(err);
		return false;
	}
}


export async function createTaskFiles(
  templateName,
  scriptPath,
  envFile,
  timerTemplate,
  scheduleFile
) {
	console.log("createTaskFiles ", templateName)
	console.log(" createTaskFiles Script Path: ",scriptPath)
  return executePythonScript(task_file_creation_script, [
	"-tN",
	templateName,
	"-t",
	"create-task-schedule",
	"-sP",
	scriptPath,
	"-e",
	envFile,
	"-tt",
	timerTemplate,
	"-s",
	scheduleFile,
  ]);
}

export async function createStandaloneTask(templateName, scriptPath, envFile) {
	console.log(" createStandaloneTask Template Name: ",templateName)

	console.log(" createStandaloneTask Script Path: ",scriptPath)

  return executePythonScript(task_file_creation_script, [
	"-tN",
	templateName,
	"-t",
	"create-task",
	"-sP",
	scriptPath,
	"-e",
	envFile,
  ]);
}

export async function createScheduleForTask(
  taskName,
  timerTemplate,
  scheduleFile
) {
  return executePythonScript(task_file_creation_script, [
	"-t",
	"create-schedule",
	"-n",
	taskName,
	"-tt",
	timerTemplate,
	"-s",
	scheduleFile,
  ]);
}

export async function removeTask(taskName) {
  return executePythonScript(remove_task_script, [taskName]);
}

export async function runTask(taskName) {
  return executePythonScript(run_task_script, [taskName]);
}

export async function stopTask(taskName) {
	return executePythonScript(stop_task_script, [taskName]);
}

export async function setEnvFlag(unitName: string, key: string, value: string) {
	return executePythonScript(set_env_flag_script, [unitName, key, value]);
}

//change the first letter of a word to upper case
export const upperCaseWord = (word) => {
  let lowerCaseWord = word.toLowerCase();
  let firstLetter = lowerCaseWord.charAt(0);
  let remainingLetters = lowerCaseWord.substring(1);
  let firstLetterCap = firstLetter.toUpperCase();
  return firstLetterCap + remainingLetters;
};

export function boolToYesNo(state: boolean) {
  if (state == true) {
	return "Yes";
  } else if (state == false) {
	return "No";
  }
}

export function formatTemplateName(templateName) {
  // Split the string into words using space as the delimiter
  let words = templateName.split(" ");
  // Capitalize the first letter of each word and lowercase the rest
  let formattedWords = words.map(
	(word) => word.charAt(0).toUpperCase() + word.slice(1).toLowerCase()
  );
  // Join the words without spaces
  let formattedTemplateName = formattedWords.join("");
  return formattedTemplateName;
}

export function validateNumber(field, number) {
  if (isNaN(number) || number < 0) {
	// errorList.value.push(`${field} must be a valid non-negative number.`);
	return false;
  } else {
	return true;
  }
}

export async function getDisks(diskGroup: Ref<DiskData[]>): Promise<'available' | 'empty' | 'unavailable'> {
	diskGroup.value = [];
	let result;
	try {
		result = await execCommand(["lsdev", "-jdHmtTsfcp"], { superuser: "try" }, false);
	} catch (error) {
		if (error instanceof NotFound) return 'unavailable';
		throw error;
	}
	const { stdout, stderr, exitStatus } = result;
	// lsdev emits no JSON when dmap cannot identify a chassis.
	if (!stdout.trim() && /Unable to determine server model[^\n]*(?:Run ['"]?dmap)?/i.test(stderr)) {
		return 'unavailable';
	}
	if (exitStatus !== 0) throw new Error(stderr.trim() || `Disk discovery failed (exit ${exitStatus}).`);
	if (!stdout.trim()) return 'unavailable';
	const data = JSON.parse(stdout);
	if (!Array.isArray(data.rows) || data.rows.some(row => !Array.isArray(row))) {
		throw new Error('Disk discovery returned an invalid drive map.');
	}
	diskGroup.value = data.rows.flat().filter(disk => disk.occupied).map(disk => ({
		name: disk['bay-id'],
		capacity: disk.capacity,
		model: disk['model-name'],
		type: disk.disk_type,
		phy_path: disk['dev-by-path'],
		sd_path: disk.dev,
		vdev_path: `/dev/disk/by-vdev/${disk['bay-id']}`,
		serial: disk.serial,
		health: disk.health,
		temp: disk['temp-c'],
	}));
	return diskGroup.value.length ? 'available' : 'empty';
}

export function getDiskIDName(
  disks: DiskData[],
  diskIdentifier: string,
  selectedDiskName: string
) {
  const phyPathPrefix = "/dev/disk/by-path/";
  const sdPathPrefix = "/dev/";
  const foundDisk = disks.find((disk) => disk.name === selectedDiskName);
  let diskName = "";
  let diskPath = "";

  if (!foundDisk) {
    console.warn("getDiskIDName: disk not found:", selectedDiskName);
    return { diskName, diskPath };
  }

  switch (diskIdentifier) {
	case "vdev_path":
	  diskPath = foundDisk.vdev_path;
	  diskName = selectedDiskName;
	  break;
	case "phy_path":
	  diskPath = foundDisk.phy_path;
	  diskName = diskPath.replace(phyPathPrefix, "");
	  break;
	case "sd_path":
	  diskPath = foundDisk.sd_path;
	  diskName = diskPath.replace(sdPathPrefix, "");
	  break;
	default:
	  console.warn("getDiskIDName: unknown diskIdentifier:", diskIdentifier);
	  break;
  }

  return { diskName, diskPath };
}

export function truncateName(name: string, threshold: number) {
  return name.length > threshold ? name.slice(0, threshold) + "..." : name;
}

export function splitAndClean(inputString: string, isDisk: boolean) {
  // Trim any leading/trailing whitespace from string and remove both single and double quotes
  const cleanedString = inputString.trim().replace(/^['"]|['"]$/g, "");

  // Split the input string by comma
  const parts = cleanedString.split(",");

  // Trim any leading/trailing whitespace from each part and optionally remove the disk prefix
  const cleanedParts: string[] = parts.map((part) => {
	let cleanedPart = part.trim();
	// if (isDisk) {
	//     cleanedPart = cleanedPart.replace(/^\/dev\/disk\/by-vdev\//, '');
	// }
	return cleanedPart;
  });

  return cleanedParts;
}

export async function checkLocalPathExists(localPathStr: string): Promise<boolean> {
	try {
		const { proc } = await runCommand(["test", "-e", localPathStr], { superuser: "try" });
		// exitStatus 0 → path exists; non-zero → does not
		return proc.exitStatus === 0;
	} catch (err) {
		// Transport/driver errors (not just non-zero exit)
		console.error("Unexpected error:", err);
		throw new Error(`Failed to check path existence: ${(err as any)?.message ?? String(err)}`);
	}
}

export async function checkRemotePathExists(remoteName: string, remotePathStr: string) {
	try {
		const { proc } = await runCommand(
			["rclone", "lsf", `${remoteName}:${remotePathStr}`],
			{ superuser: "try" }
		);

		if (proc.exitStatus === 0) {
			console.log("path exists");
			return true;
		}

		console.log("Path does not exist");
		return false;
	} catch (err) {
		console.error("Unexpected error:", err);
		return false;
	}
}

function posixShellQuote(arg: string): string {
	return `'${String(arg).replace(/'/g, "'\\''")}'`;
}

function buildSafeSshCommand(
	user: string,
	host: string,
	port: string | undefined,
	remoteArgs: string[]
): string[] {
	const u = String(user || "").trim();
	const h = String(host || "").trim();
	const p = String(port || "22").trim();
	if (!/^[A-Za-z0-9._-]+$/.test(u) || u.startsWith("-")) {
		throw new Error(`Invalid SSH user: ${u}`);
	}
	if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$/.test(h) || h.startsWith("-")) {
		throw new Error(`Invalid SSH host: ${h}`);
	}
	if (!/^\d+$/.test(p) || Number(p) < 1 || Number(p) > 65535) {
		throw new Error(`Invalid SSH port: ${p}`);
	}
	const cmd = [
		"ssh",
		"-o", "BatchMode=yes",
		"-o", "ConnectTimeout=10",
		"-o", "StrictHostKeyChecking=accept-new",
	];
	if (p !== "22") {
		cmd.push("-p", p);
	}
	const remoteCmd = remoteArgs.map(posixShellQuote).join(" ");
	cmd.push("--", `${u}@${h}`, remoteCmd);
	return cmd;
}

export async function isDatasetEmpty(
	mountpoint,
	user?: string,
	host?: string,
	port?: string
) {
	try {
		const baseCommand = ["ls", "-la", "--", `/${mountpoint}`];
		const command = user && host
			? buildSafeSshCommand(user, host, port, baseCommand)
			: baseCommand;

		const { stdout } = await runCommand(command, { superuser: "try" });

		const lines = stdout.split("\n");
		const pattern =
			/^\S+\s+\d+\s+\S+\s+\S+\s+\d+\s+\w+\s+\d+\s+\d+:\d+\s+(\.|\.\.)$/;

		const matches = lines.filter((line) => pattern.test(line));

		if (matches.length <= 2) {
			console.log(`dataset at /${mountpoint} is empty`);
			return true;
		} else {
			console.log(`dataset at /${mountpoint} is NOT empty`);
			return false;
		}
	} catch (err) {
		console.error(`Error checking dataset contents: ${String(err)}`);
		return false;
	}
}

export async function doSnapshotsExist(
	filesystem: string,
	user?: string,
	host?: string,
	port?: string
) {
	try {
		const baseCommand = ["zfs", "list", "-H", "-t", "snapshot", filesystem];
		const command = user && host
			? buildSafeSshCommand(user, host, port, baseCommand)
			: baseCommand;

		const { stdout } = await runCommand(command, { superuser: "try" });

		const trimmed = stdout.trim();
		if (!trimmed) {
			console.log("No snapshots found.");
			return false;
		}

		const lines = trimmed.split("\n");
		if (lines.length > 0) {
			console.log("Snapshots exist, must overwrite dataset to continue.");
			return true;
		}

		return false;
	} catch (err) {
		console.error(`Error checking dataset contents: ${String(err)}`);
		return null;
	}
}

export type ZfsSnap = {
	name: string;      // tank/fs@stamp
	guid: string;
	creation: number;  // epoch seconds
	taskTag?: string;
};

const ZFS_TASK_PROP = 'com.45drives_scheduler:task_name';

function snapshotSuffix(fullSnapName: string): string {
	const idx = fullSnapName.indexOf('@');
	return idx >= 0 ? fullSnapName.slice(idx + 1) : fullSnapName;
}

export function isTaskSnapshotName(fullSnapName: string, taskName: string, customName = ''): boolean {
	const suffix = snapshotSuffix(fullSnapName);
	const tn = (taskName || '').trim();
	const cn = (customName || '').trim();

	if (!tn) return false;

	const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
	if (cn && new RegExp(`^${esc(cn)}-t\\d+-\\d{4}`).test(suffix)) return true;
	if (new RegExp(`^${esc(tn)}-t\\d+-\\d{4}`).test(suffix)) return true;
	if (cn && suffix.startsWith(`${cn}-`)) return true;
	if (suffix.startsWith(`${tn}-`)) return true;
	if (cn && suffix.startsWith(`${cn}-${tn}-`)) return true;

	return false;
}

export function filterDatasetSnapshots(snaps: ZfsSnap[], dataset: string): ZfsSnap[] {
	const ds = (dataset || '').trim();
	return (snaps || []).filter((snap) => (snap.name || '').split('@', 1)[0] === ds);
}

export function filterTaskSnapshots(snaps: ZfsSnap[], taskName: string, customName = ''): ZfsSnap[] {
	return (snaps || []).filter((snap) => {
		const taggedOwner = (snap.taskTag || '').trim();
		if (taggedOwner) {
			return taggedOwner === taskName;
		}
		return isTaskSnapshotName(snap.name, taskName, customName);
	});
}

// Local or remote snapshot listing
export async function listSnapshots(
	dataset: string,
	user?: string,
	host?: string,
	port?: string
): Promise<ZfsSnap[]> {
	const base = ["zfs", "list", "-H", "-o", "name,guid,creation", "-t", "snapshot", "-r", dataset];
	let cmd: string[];
	let tagCmd: string[];
	const tagCmdBase = [
		"zfs", "get", "-H", "-t", "snapshot", "-o", "name,property,value", ZFS_TASK_PROP, "-r", dataset
	];
	try {
		cmd = user && host ? buildSafeSshCommand(user, host, port, base) : base;
		tagCmd = user && host ? buildSafeSshCommand(user, host, port, tagCmdBase) : tagCmdBase;
	} catch (err) {
		console.error("listSnapshots invalid SSH target:", err);
		return [];
	}

	// Fire both zfs calls in parallel over the same SSH host instead of waiting on
	// each round-trip serially; halves the wall-clock time of a remote lookup.
	const [listResult, tagResult] = await Promise.allSettled([
		runCommand(cmd, { superuser: "try" }),
		runCommand(tagCmd, { superuser: "try" }),
	]);

	if (listResult.status === "rejected") {
		console.error("listSnapshots error:", listResult.reason);
		return [];
	}

	const snaps: ZfsSnap[] = listResult.value.stdout
		.trim()
		.split("\n")
		.filter(Boolean)
		.map(line => {
			const [name, guid, cstr] = line.split(/\s+/, 3);
			const ms = Date.parse(cstr);
			const creation = Number.isFinite(ms) ? Math.floor(ms / 1000) : 0;
			return { name, guid, creation };
		});

	if (tagResult.status === "fulfilled") {
		const tagMap = new Map<string, string>();
		for (const line of tagResult.value.stdout.trim().split("\n").filter(Boolean)) {
			const parts = line.split("\t");
			if (parts.length < 3) continue;
			const [name, prop, value] = parts;
			if (prop === ZFS_TASK_PROP && value && value !== '-') {
				tagMap.set(name, value);
			}
		}
		for (const snap of snaps) {
			snap.taskTag = tagMap.get(snap.name);
		}
	}
	// Tag lookups are best-effort. Matching falls back to snapshot names on failure.

	snaps.sort((a, b) => a.creation - b.creation);
	return snaps;
}

// Bytes stored by a dataset and its children; null when the query fails.
export async function datasetUsedBytes(
	dataset: string,
	user?: string,
	host?: string,
	port?: string
): Promise<number | null> {
	const base = ["zfs", "get", "-H", "-p", "-o", "value", "usedbydataset,usedbychildren", dataset];

	try {
		const cmd = user && host ? buildSafeSshCommand(user, host, port, base) : base;
		const result = await runCommand(cmd, { superuser: "try" });
		const values = result.stdout.trim().split("\n").filter(Boolean).map(v => Number(v.trim()));
		if (!values.length || values.some(v => !Number.isFinite(v))) return null;
		return values.reduce((total, v) => total + v, 0);
	} catch (err) {
		console.error("datasetUsedBytes error:", err);
		return null;
	}
}

// Find most-recent common by GUID
export function mostRecentCommonSnapshot(src: ZfsSnap[], dst: ZfsSnap[]): ZfsSnap | null {
	const srcByGuid = new Map(src.map(s => [s.guid, s]));
	let best: ZfsSnap | null = null;
	for (const d of dst) {
		const s = srcByGuid.get(d.guid);
		if (s && (!best || s.creation > best.creation)) best = s;
	}
	return best;
}

// Is destination ahead of the common base?
export function destAheadOfCommon(src: ZfsSnap[], dst: ZfsSnap[], common: ZfsSnap): boolean {
	const srcGuids = new Set(src.map(s => s.guid));
	// any dest snapshot after common.creation that source does NOT have?
	return dst.some(d => d.creation > common.creation && !srcGuids.has(d.guid));
}

export async function ensurePasswordlessSSH(
	host: string,
	user: string = "root",
	port: number | string = 22,
	password?: string,
	quiet: boolean = true
): Promise<{ success: boolean; message: string; reason?: string; detail?: string; data?: any; raw?: string; status?: number }> {
	const args = ["--host", host, "--user", user, "--port", String(port), "--key-type", "auto"];
	if (password) args.push("--password-stdin");
	if (quiet) args.push("--quiet");

	const argv = ["/usr/bin/env", "python3", "-c", ensure_ssh_script, ...args];

	try {
		// Password goes over stdin so it never lands in the process table.
		const proc: any = await execCommandWithStdin(
			argv,
			(password ?? "") + "\n",
			{ superuser: "try" },
			/* failIfNonZero */ false
		);
		const stdout = proc.stdout;

		const parsed = safeParseJsonLoose(stdout);
		const stderr = proc.stderr;

		if (parsed?.success === true || proc?.exitStatus === 0) {
			return {
				success: true,
				message: parsed?.message || stdout || "OK",
				data: parsed || undefined,
				raw: stdout,
				status: proc?.exitStatus,
			};
		}

		return {
			success: false,
			message: parsed?.message || stderr || stdout || "Unknown error",
			reason: parsed?.reason,
			detail: parsed?.detail,
			data: parsed || undefined,
			raw: stdout || stderr,
			status: proc?.exitStatus,
		};
	} catch (err: any) {
		const msg = (err?.message ?? String(err));
		return {
			success: false,
			message: msg,
			reason: "exec_failed",
			detail: "The SSH setup helper could not be run on this server. Check that python3 and the openssh client are installed.",
			raw: msg,
		};
	}
}

export type SshOutcome = 'ok-local' | 'ok-already' | 'ok-configured' | 'failed' | 'error';

export interface TestOrSetupSSHResult {
	success: boolean;
	outcome: SshOutcome;
	message: string;
	reason?: string;
	detail?: string;
	details?: any;
}

export async function testOrSetupSSH(opts: {
	host: string;
	user?: string;
	port?: number | string;
	password?: string;            // preferred: value read straight from the form
	passwordRef?: Ref<string>;   // cleared if provided
	onEvent?: (e: { type: 'info' | 'success' | 'error'; title: string; message: string }) => void; // optional hook
}): Promise<TestOrSetupSSHResult> {
	const host = (opts.host || '').trim();
	const user = (opts.user || 'root').trim();
	const port = opts.port ?? 22;

	if (!host) {
		opts.onEvent?.({ type: 'success', title: 'Local Transfer', message: 'No remote host specified. SSH not required.' });
		return { success: true, outcome: 'ok-local', message: 'Local transfer (no host)' };
	}

	try {
		const pre = await testSSH(`${user}@${host}`);
		if (pre) {
			opts.onEvent?.({ type: 'success', title: 'Connection Successful!', message: 'Passwordless SSH connection established.' });
			return { success: true, outcome: 'ok-already', message: 'Passwordless already works' };
		}
	} catch {
		// ignore; proceed to setup attempt
	}

	opts.onEvent?.({
		type: 'info',
		title: 'Setting up SSH…',
		message: `Passwordless SSH not detected for ${user}@${host}. Generating/installing a key…`
	});

	try {
		const password = opts.password ?? opts.passwordRef?.value;
		const res = await ensurePasswordlessSSH(host, user, port, password, /*quiet*/ true);
		if (opts.passwordRef) opts.passwordRef.value = ''; // always scrub

		if (res.success) {
			opts.onEvent?.({ type: 'success', title: 'SSH Ready', message: 'Passwordless SSH is configured.' });
			return { success: true, outcome: 'ok-configured', message: res.message || 'Configured', details: res.data };
		} else {
			const shown = [res.message, res.detail].filter(Boolean).join(' ');
			opts.onEvent?.({ type: 'error', title: 'SSH Setup Failed', message: shown.toString().slice(0, 800) || 'Unknown error' });
			return { success: false, outcome: 'failed', message: res.message || 'Failed', reason: res.reason, detail: res.detail, details: res.data };
		}
	} catch (err: any) {
		if (opts.passwordRef) opts.passwordRef.value = '';
		const msg = (err?.message || errorString(err) || 'Unknown error').toString().slice(0, 800);
		opts.onEvent?.({ type: 'error', title: 'SSH Setup Error', message: msg });
		return { success: false, outcome: 'error', message: msg, reason: 'exec_failed' };
	}
}

// Shared permission object for admin privilege checking
let adminPermission: any = null;

// Helper: wait for the permission object to resolve its initial state
async function waitForPermission(perm: any): Promise<void> {
	return new Promise(resolve => {
		// If the library has already determined .allowed, resolve on next tick
		if (typeof perm.allowed !== "undefined") {
			resolve();
			return;
		}
		// Otherwise wait for the first 'changed' event
		const onChanged = () => {
			perm.removeEventListener?.("changed", onChanged);
			resolve();
		};
		perm.addEventListener?.("changed", onChanged);
		// Some cockpit versions also expose .watch; fall back to a microtask if events aren't available
		setTimeout(resolve, 0);
	});
}

export function getAdminPermission(): any {
	if (!adminPermission) {
		adminPermission = (window as any).cockpit.permission({ admin: true });
	}
	return adminPermission;
}

export async function currentUserIsPrivileged(): Promise<boolean> {
	const u = await (window as any).cockpit.user();
	const groups: string[] = u?.groups || [];
	
	// Use shared permission object for "admin" actions
	const perm = getAdminPermission();
	
	// Give the permission object a beat to populate .allowed (handles async refresh)
	await waitForPermission(perm);
	
	// Prefer cockpit permission (detects sudo/polkit), fallback to group membership
	const isAdminByPermission = !!perm.allowed;
	const isAdminByGroup = (u?.id === 0) || groups.includes('wheel') || groups.includes('sudo') || groups.includes('admin');
	
	const result = isAdminByPermission || isAdminByGroup;
	
	// Debug logging
	// console.log('[Task Scheduler] Privilege check:', {
	// 	username: u?.name,
	// 	uid: u?.id,
	// 	groups,
	// 	permissionAllowed: perm.allowed,
	// 	isAdminByPermission,
	// 	isAdminByGroup,
	// 	finalResult: result
	// });
	
	return result;
}


// Paths are written to a line-based systemd EnvironmentFile and passed to rsync/rclone as
// argv, so control characters are the only genuinely unsafe input — a newline would let a
// folder name inject extra env keys. Every other byte is legal in a POSIX filename.
const CONTROL_CHARS = /[\x00-\x1f\x7f]/;

export function validateLocalPath(path: string): boolean {
	if (CONTROL_CHARS.test(path)) return false;
	// rsync reads a colon before the first slash as "host:path", so a relative path
	// containing one would silently become a remote transfer.
	const firstSlash = path.search(/[\\/]/);
	const firstColon = path.indexOf(':');
	if (firstColon !== -1 && (firstSlash === -1 || firstColon < firstSlash)) {
		return /^[a-zA-Z]:[\\/]/.test(path); // Windows drive letter is the one legal case
	}
	return true;
}

export function validateRemotePath(path: string): boolean {
	if (CONTROL_CHARS.test(path)) return false;
	// rclone form: remoteName:bucket/path
	return /^[\w\-.]+:/.test(path);
}

export function validateHostname(host: string): boolean {
	if (host === '' || host.length > 253 || host.endsWith('.')) return false;
	const label = /^[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?$/;
	return host.split('.').every(part => label.test(part));
}
