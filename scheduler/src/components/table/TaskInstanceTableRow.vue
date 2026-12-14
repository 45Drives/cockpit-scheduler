<template>
	<tr :class="isExpanded ? 'border-2 border-red-700 dark:border-red-800 bg-default' : 'border border-default border-collapse '"
		class="grid w-full text-center items-center rounded-sm p-1"
		:style="{ 'grid-template-columns': deleteMode ? 'minmax(0,auto) minmax(0,3fr) minmax(7rem,1.25fr) minmax(0,2.5fr) minmax(7rem,1fr) minmax(8rem,1.5fr)' : 'minmax(0,3fr) minmax(7rem,1.25fr) minmax(0,2.5fr) minmax(7rem,1fr) minmax(8rem,1.5fr)' }">
		<!-- Delete mode checkbox -->
		<td v-if="deleteMode" class="flex items-center justify-center border-r border-default px-2">
			<input type="checkbox" :checked="selected" @change="emit('update:selected', !selected)" :aria-label="`Select ${taskInstance.name} for deletion`"
				class="h-4 w-4 rounded border-gray-300 text-red-600 focus:ring-red-500 cursor-pointer" />
		</td>
		<!-- Name -->
		<td :title="taskInstance.name"
			class="min-w-0 truncate text-base font-medium text-default border-r border-default text-left ml-2">
			{{ taskInstance.name }}
		</td>

		<!-- Status -->
		<td :title="taskInstance.schedule.enabled ? statusText : 'Disabled'"
			class="min-w-0 truncate text-xs font-medium text-default border-r border-default">
			<span :class="taskStatusBadgeClass(statusText)">
				{{ statusText || 'N/A' }}
			</span>
		</td>

		<!-- Last run -->
		<td :title="lastRunText" class="min-w-0 truncate text-sm font-medium border-r border-default text-left ml-2">
			<span>{{ lastRunText }}</span>
		</td>

		<!-- Scheduled toggle -->
		<td class="text-base font-medium text-default border-r border-default text-left">
			<Switch v-model="scheduleEnabledModel" :disabled="taskInstance.schedule.intervals.length === 0" :title="taskInstance.schedule.intervals.length > 0
				? `Schedule is ${taskInstance.schedule.enabled ? 'Enabled' : 'Disabled'}`
				: 'No Schedule Found, Manage Schedule + add intervals to Enable'" :class="[
				taskInstance.schedule.intervals.length === 0
					? 'bg-gray-300 dark:bg-gray-400 cursor-not-allowed'
					: taskInstance.schedule.enabled
						? 'bg-success'
						: 'bg-well',
				'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-slate-600 focus:ring-offset-2 ml-2'
			]">
				<span class="sr-only">Toggle schedule</span>
				<span aria-hidden="true" :class="[
					taskInstance.schedule.enabled ? 'translate-x-5' : 'translate-x-0',
					'pointer-events-none inline-block h-5 w-5 transform rounded-full bg-default shadow ring-0 transition duration-200 ease-in-out'
				]" />
			</Switch>
		</td>

		<!-- Actions -->
		<td class="text-base font-medium text-default border-default m-1">
			<button v-if="isExpanded" @click="toggleTaskDetails()"
				class="btn w-full text-gray-50 bg-red-700 hover:bg-red-800 dark:hover:bg-red-900 dark:bg-red-800">
				Close Details
			</button>
			<button v-else @click="toggleTaskDetails()" class="btn w-full btn-secondary">
				View Details
			</button>
		</td>

		<!-- Progress bar (full width row) -->
		<td v-if="showProgressBar" class="col-span-full h-full px-2 mx-2 py-1 border-t border-default">
			<div>
				<div class="w-full bg-slate-200 dark:bg-slate-700 h-2 rounded overflow-hidden">
					<div v-if="!isIndeterminate" class="h-2 rounded transition-all duration-300" :class="progressBarClass"
						:style="{ width: Math.min(progress ?? 0, 100) + '%' }"></div>
					<div v-else class="h-2 rounded w-1/4 animate-indeterminate bg-blue-500 dark:bg-blue-400"></div>
				</div>
				<div class="text-xs mt-1 text-muted">
					<span v-if="!isIndeterminate">{{ progressText }}</span>
					<span v-else class="animate-pulse">{{ progressLabel || 'Running…' }}</span>
				</div>
			</div>
		</td>

		<!-- Expanded details -->
		<td v-if="isExpanded" class="col-span-full px-3 py-3 border-t border-default">
			<TaskInstanceDetails :task="taskInstance" :isRunning="isRunning" @dryRunTask="dryRunBtn"
				@resumeTask="resumeBtn" />

			<!-- Primary actions -->
			<div class="flex flex-wrap gap-2 justify-center mt-4 pt-4 border-t border-default">
				<button v-if="isRunning" @click="stopTaskBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-danger">
					Stop Now
					<StopIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button v-else-if="isRetryingFailure" @click="stopTaskBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-danger">
					Stop Retries
					<StopIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button v-else @click="runTaskBtn()"
					class="flex flex-row min-h-fit flex-nowrap btn btn-success">
					Run Now
					<PlayIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button @click="editTaskBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-secondary">
					Edit Task
					<PencilIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button @click="manageScheduleBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-primary">
					Manage Schedule
					<CalendarDaysIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button @click="viewLogsBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-secondary">
					View Logs
					<TableCellsIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button @click="viewNotesBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-secondary">
					Notes
					<PencilSquareIcon class="h-5 ml-2 mt-0.5" />
				</button>
				<button @click="removeTaskBtn()" class="flex flex-row min-h-fit flex-nowrap btn btn-danger">
					Remove
					<TrashIcon class="h-5 ml-2 mt-0.5" />
				</button>
			</div>
		</td>
	</tr>

	<!-- Enable/Disable confirmation dialogs -->
	<div v-if="showEnablePrompt">
		<component :is="enableDialog" @close="updateShowEnablePrompt" :showFlag="showEnablePrompt"
			title="Enable Schedule" message="Do you wish to enable the schedule for this task?" :confirmYes="enableYes"
			:confirmNo="enableNo" :operating="enabling" operation="enabling" />
	</div>

	<div v-if="showDisablePrompt">
		<component :is="disableDialog" @close="updateShowDisablePrompt" :showFlag="showDisablePrompt"
			title="Disable Schedule"
			:message="liveIsRunning(taskInstance)
				? 'This task is currently running. Disabling the schedule will prevent future runs, but the current execution will finish.'
				: 'Do you wish to disable the schedule for this task?'"
			:confirmYes="disableYes" :confirmNo="disableNo" :operating="disabling" operation="disabling" />
	</div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch, computed } from 'vue';
import {
	PlayIcon,
	PencilIcon,
	TrashIcon,
	CalendarDaysIcon,
	TableCellsIcon,
	PencilSquareIcon,
	StopIcon,
} from '@heroicons/vue/24/outline';
import { Switch } from '@headlessui/vue';
import { injectWithCheck } from '../../composables/utility';
import { schedulerInjectionKey, logInjectionKey } from '../../keys/injection-keys';
import TaskInstanceDetails from './TaskInstanceDetails.vue';
import { useLiveTaskStatus, taskStatusBadgeClass } from '../../composables/useLiveTaskStatus';
import { isPageHidden } from '../../utils/pageVisibility';

interface TaskInstanceTableRowProps {
	task: TaskInstanceType;
	isExpanded: boolean;
	deleteMode?: boolean;
	selected?: boolean;
	/** Status text from the parent's global poller (avoids per-row polling) */
	globalStatus?: string;
	/** Last run text from the parent's global poller */
	globalLastRun?: string;
}

const props = withDefaults(defineProps<TaskInstanceTableRowProps>(), {
	deleteMode: false,
	selected: false,
});
const taskInstance = ref(props.task);

const myScheduler = injectWithCheck(schedulerInjectionKey, 'scheduler not provided!');
const myTaskLog = injectWithCheck(logInjectionKey, 'log not provided!');

// Keep taskInstance in sync if parent replaces the object
watch(
	() => props.task,
	(newTask) => {
		taskInstance.value = newTask;
	},
	{ deep: true }
);

const isExpanded = computed(() => props.isExpanded);

// useLiveTaskStatus expects an array ref of tasks
const tasksRef = ref<TaskInstanceType[] | null | undefined>([taskInstance.value]);

const live = useLiveTaskStatus(tasksRef, myScheduler, myTaskLog, {
	intervalMs: 1500,
	completedWindowMs: 30_000,
});


const {
	start,
	stop,
	refreshAll,
	statusFor,
	lastRunFor,
	isCompleted: liveIsCompleted,
	isRunningNow: liveIsRunning,
	isFailed: liveIsFailed,
	isInactive: liveIsInactive,
} = live;

// Keep tasksRef up to date when this row's task changes
watch(
	taskInstance,
	(t) => {
		tasksRef.value = t ? [t] : [];
		// refreshAll();
	},
	{ deep: true }
);

const manualRunUntil = ref<number>(0);

type ManualAction = 'dryRun' | 'resume' | null;
const manualAction = ref<ManualAction>(null);
const stickyLastRunText = ref<string>('');

function isMeaningfulLastRun(text: string | undefined) {
	if (!text) return false;
	const lower = text.toLowerCase();
	return lower !== "task hasn't run yet." && lower !== 'running now...';
}

const currentLastRun = computed(() => lastRunFor(taskInstance.value) || props.globalLastRun || '');

watch(currentLastRun, (value) => {
	if (isMeaningfulLastRun(value)) {
		stickyLastRunText.value = value;
	}
}, { immediate: true });

function markManualRun(windowMs = 60_000, action: ManualAction = null) {
	manualRunUntil.value = Date.now() + windowMs;
	manualAction.value = action;
	if (windowMs > 0) {
		// A fresh manual action is starting, so the previous run's "Completed at ..." text
		// must not be mistaken by isRunning below for this new run already being finished.
		stickyLastRunText.value = '';
	}
}

function clearManualAction(keepWindowMs = 60_000) {
	manualAction.value = null;
	manualRunUntil.value = Date.now() + keepWindowMs;
}

// Text shown in the Status column, with manual wording
const statusText = computed(() => {
	if (manualAction.value === 'dryRun') return 'Dry Running...';
	if (manualAction.value === 'resume') return 'Attempting Resume...';

	// Prefer own live data (when expanded/polling), fall back to global poller data
	const baseRaw = statusFor(taskInstance.value) || props.globalStatus;
	const enabled = taskInstance.value?.schedule?.enabled ?? false;
	const now = Date.now();
	const manualWindowActive = !enabled && now < manualRunUntil.value;

	// If no live status yet, provide simple fallbacks
	const base = baseRaw || (enabled ? 'Checking...' : 'Disabled');

	// Manual-only tasks (no schedule enabled) get special wording
	if (!enabled) {
		const running = liveIsRunning(taskInstance.value);
		const completed = liveIsCompleted(taskInstance.value);
		const hasRun = !!(lastRunFor(taskInstance.value) && !lastRunFor(taskInstance.value)?.includes("hasn't run"));
		const hasCompletedHistory = stickyLastRunText.value.toLowerCase().includes('completed at');

		// While we're in the manual window, be explicit
		if (manualWindowActive) {
			if (running) return 'Running (manual)';
			if (completed && hasRun) return 'Completed (manual)';
			if (hasCompletedHistory) return 'Completed (manual)';
		}

		// Outside window, still keep "Completed (manual)" instead of plain "Completed"
		if (completed && hasRun) return 'Completed (manual)';
		if (hasCompletedHistory) return 'Completed (manual)';
	}

	return base;
});

// Text shown in the "Last run" column
const lastRunText = computed(() => {
	if (isMeaningfulLastRun(currentLastRun.value)) return currentLastRun.value;
	if (stickyLastRunText.value) return stickyLastRunText.value;
	return "Task hasn't run yet.";
});

// Boolean flags wrapped for the template
const isRunning = computed(() => {
	if (manualAction.value === 'dryRun' || manualAction.value === 'resume') {
		return true;
	}

	const enabled = taskInstance.value?.schedule?.enabled ?? false;
	const now = Date.now();
	const manualWindowActive = !enabled && now < manualRunUntil.value;

	// If the task has failed, never show as running
	if (liveIsFailed(taskInstance.value)) return false;

	if (liveIsRunning(taskInstance.value)) return true;

	// Check global status when own poller isn't active (collapsed row)
	if (props.globalStatus) {
		const gl = props.globalStatus.toLowerCase();
		if (gl.includes('failed')) return false;
		if (gl.includes('active (running)') || gl.includes('starting') || gl.includes('running')) return true;
	}

	// Same sticky "completed" memory the Status column uses. Closing details tears down
	// this row's own live poller (statusMap cleared), which makes liveIsCompleted/
	// liveIsFailed/liveIsInactive all read as "unknown" rather than "completed" — without
	// this check the manual window below wrongly kept showing the progress bar as running
	// indefinitely after a manual task actually finished.
	if (stickyLastRunText.value.toLowerCase().includes('completed at')) return false;

	if (manualWindowActive && !liveIsCompleted(taskInstance.value) && !liveIsFailed(taskInstance.value) && !liveIsInactive(taskInstance.value)) {
		return true;
	}

	return false;
});

watch(
	() => statusFor(taskInstance.value) || props.globalStatus || '',
	(s) => {
		if (manualAction.value !== null) {
			const lower = s.toLowerCase();
			const stillRunning = lower.includes('active (running)') || lower.includes('starting') || lower.includes('running');
			if (!stillRunning) {
				manualAction.value = null;
			}
		}
	}
);

const isCompleted = computed(() => liveIsCompleted(taskInstance.value));
const isFailed = computed(() => liveIsFailed(taskInstance.value));
const isInactive = computed(() => liveIsInactive(taskInstance.value));
const isRetryingFailure = computed(() => {
	const s = (statusText.value || '').toLowerCase();
	return s.includes('failed') && s.includes('restarting');
});

// Progress tracking (separate from status)
const progress = ref<number | null>(null);
const progressLabel = ref<string | null>(null);
const showProgressBar = computed(() => isRunning.value);
const isIndeterminate = computed(() => isRunning.value && progress.value === null);
const progressText = computed(() => {
	if (isIndeterminate.value) return progressLabel.value ?? '';
	const pct = `${(progress.value ?? 0).toFixed(1)}%`;
	return progressLabel.value ? `${progressLabel.value} — ${pct}` : pct;
});

let progressInFlight = false;

async function updateProgress(task: TaskInstanceType) {
	// Only poll progress when the task is actually running to avoid
	// reading stale StatusText values from a previous completed run.
	if (!isRunning.value) {
		progress.value = null;
		progressLabel.value = null;
		return;
	}
	// A slow systemctl call must not let the next tick stack another spawn.
	if (progressInFlight || isPageHidden()) return;
	progressInFlight = true;
	try {
		const result = await myScheduler.getTaskProgress(task);
		// Keep the last known percent when a poll lands on a status without
		// one ("Starting transfer…", "Finishing up…"). Dropping to null
		// mid-run flips the bar to the indeterminate animation, which reads
		// as the task bouncing between a partial percentage and 100%.
		// A byte-count status is different: no percentage exists any more,
		// so holding the stale one would misreport a long replay phase.
		if (result?.indeterminate) {
			progress.value = null;
		} else if (typeof result?.percent === 'number' && Number.isFinite(result.percent)) {
			progress.value = result.percent;
		}
		progressLabel.value = result?.label ?? null;
	} catch (e) {
		console.error('Failed to get progress:', e);
	} finally {
		progressInFlight = false;
	}
}

const progressBarClass = computed(() => {
	const s = (statusText.value || '').toLowerCase();

	if (s.includes('failed') || s.includes('error')) {
		return 'bg-red-600';
	}

	if (s.includes('completed')) {
		return 'bg-green-600';
	}

	if (
		s.includes('active (running)') ||
		s.includes('running (manual)') ||
		s.includes('running now') ||
		s.includes('starting') ||
		s.includes('activating')
	) {
		return 'bg-green-600';
	}

	if (s.includes('inactive (disabled)') || s.includes('disabled')) {
		return 'bg-slate-400';
	}

	return 'bg-slate-400';
});

// Emits
const emit = defineEmits([
	'runTask',
	'dryRunTask',
	'resumeTask',
	'manageSchedule',
	'removeTask',
	'editTask',
	'viewLogs',
	'toggleDetails',
	'viewNotes',
	'stopTask',
	'update:selected',
]);

async function runTaskBtn() {
	emit('runTask', taskInstance.value);
}

async function dryRunBtn() {
	emit('dryRunTask', taskInstance.value);
}

async function resumeBtn() {
	emit('resumeTask', taskInstance.value);
}

async function stopTaskBtn() {
	emit('stopTask', taskInstance.value);
	refreshAll();
	updateProgress(taskInstance.value);
}

function manageScheduleBtn() {
	emit('manageSchedule', taskInstance.value);
}

function removeTaskBtn() {
	emit('removeTask', taskInstance.value);
}

function editTaskBtn() {
	emit('editTask', taskInstance.value);
}

function viewLogsBtn() {
	emit('viewLogs', taskInstance.value);
}

function viewNotesBtn() {
	emit('viewNotes', taskInstance.value);
}

function toggleTaskDetails() {
	emit('toggleDetails', taskInstance.value.name);
}

// Confirmation dialog loader (shared)
async function loadConfirmationDialog(dialogRef: any) {
	const module = await import('../../components/common/ConfirmationDialog.vue');
	dialogRef.value = module.default;
}

// Enable Task Dialog Logic
const showEnablePrompt = ref(false);
const enableDialog = ref<any>();
const enabling = ref(false);

// Disable Task Dialog Logic
const showDisablePrompt = ref(false);
const disableDialog = ref<any>();
const disabling = ref(false);

const enableYes = async () => {
	enabling.value = true;
	await myScheduler.enableSchedule(taskInstance.value);
	await refreshAll();
	enabling.value = false;
	showEnablePrompt.value = false;
};
const enableNo = () => {
	showEnablePrompt.value = false;
};
const updateShowEnablePrompt = (v: boolean) => {
	showEnablePrompt.value = v;
};

const disableYes = async () => {
	disabling.value = true;
	await myScheduler.disableSchedule(taskInstance.value);
	await refreshAll();
	disabling.value = false;
	showDisablePrompt.value = false;
};
const disableNo = () => {
	showDisablePrompt.value = false;
};
const updateShowDisablePrompt = (v: boolean) => {
	showDisablePrompt.value = v;
};

const scheduleEnabledModel = computed({
	get: () => taskInstance.value.schedule.enabled,
	set: (intendedValue: boolean) => {
		// reuse your existing logic
		toggleTaskSchedule(intendedValue);
	},
});

async function toggleTaskSchedule(intendedValue: boolean) {
	if (taskInstance.value.schedule.intervals.length === 0) return;

	if (intendedValue) {
		await loadConfirmationDialog(enableDialog);
		showEnablePrompt.value = true;
	} else {
		await loadConfirmationDialog(disableDialog);
		showDisablePrompt.value = true;
	}
}


// Lifecycle: hook into live status engine + optional progress polling
let progressIntervalId: number | undefined;

onMounted(async () => {
	// Only start per-row polling when expanded — the parent's global poller
	// handles bulk status refresh for all rows. This prevents 250+ independent
	// polling intervals from overwhelming cockpit with systemctl calls.
	if (isExpanded.value) {
		start();
	}

	await updateProgress(taskInstance.value);
	progressIntervalId = window.setInterval(() => {
		// Poll progress when expanded OR when the task is actively running
		// (progress bar shows in collapsed rows too)
		if (isExpanded.value || isRunning.value) {
			updateProgress(taskInstance.value);
		}
	// }, 1500);
	}, 5000);
});

// Start/stop per-row polling when expanded state changes
watch(isExpanded, (expanded) => {
	if (expanded) {
		start();
	} else {
		stop();
		// Clear stale local status so the row falls through to globalStatus/globalLastRun.
		// Without this, the row's frozen statusMap would show stale "Completed" forever.
		live.statusMap.value = {};
		live.lastRunMap.value = {};
	}
});

onUnmounted(() => {
	stop();
	if (progressIntervalId) {
		clearInterval(progressIntervalId);
		progressIntervalId = undefined;
	}
});

// Expose for parent components (keeps old API working)
async function updateTaskStatus() {
	await refreshAll();
}
async function fetchLatestLog() {
	await refreshAll();
}

defineExpose({
	updateTaskStatus,
	fetchLatestLog,
	updateProgress,
	markManualRun,
	clearManualAction,
	isCompleted,
	isFailed,
	isInactive,
	isRunning,
});
</script>
