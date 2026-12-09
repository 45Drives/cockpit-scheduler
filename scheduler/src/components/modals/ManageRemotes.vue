<template>
    <Modal @close="closeModal" :isOpen="showManageRemotes" :margin-top="'mt-14'" :width="'w-6/12'"
        :min-width="'min-w-3/5'" :height="'h-min'" :min-height="'min-h-min'" :close-on-background-click="false"
        :closeConfirm="closeBtn">
        <template v-slot:title>
            Manage Rclone Remotes
        </template>
        <template v-slot:content>
            <div v-if="loading" class="flex items-center justify-center">
                <CustomLoadingSpinner :width="'w-32'" :height="'h-32'" :baseColor="'text-gray-200'"
                    :fillColor="'fill-gray-500'" />
            </div>
            <div v-else class="text-default">
                <div id="remotes-list" class="border-2 p-2 border-default rounded-md bg-well">
                    <h2 class="text-base font-medium text-default">Select Remote</h2>
                    <ul role="list" class="mt-2 grid grid-cols-1 gap-1 sm:grid-cols-2 sm:gap-2 lg:grid-cols-4">
                        <li v-if="existingRemotes.length > 0" v-for="remote in existingRemotes" :key="remote.name"
                            class="col-span-1 flex rounded-md shadow-sm">
                            <button @click.stop="selectRemoteBtn(remote)" @mouseenter="handleMouseEnter(remote.name)"
                                @mouseleave="handleMouseLeave(remote.name)"
                                class="flex flex-row items-center text-center h-fit w-full mt-1 btn text-white"
                                :style="getButtonStyles(isHovered(remote.name), undefined, remote)"
                                :title="remote.name">
                                <div class="rounded-full bg-white w-5 h-5">
                                    <img :src="getProviderLogo(undefined, remote)" alt="provider-logo"
                                        class="inline-block w-4 h-4" />
                                </div>
                                <div class="flex-grow px-2 py-2 text-sm" :class="truncateText">
                                    {{ remote.name }}
                                </div>
                            </button>
                        </li>
                    </ul>
                </div>
                <div v-if="!selectedRemote" class="mt-4 border rounded-md border-default p-2 bg-well">
                    Please select a remote.
                </div>
                <div v-if="selectedRemote" class="mt-2 border rounded-md border-default p-2 bg-well">
                    <div name="remote-name">
                        <div class="flex flex-row justify-between items-center">
                            <div class="flex flex-row justify-between items-center">
                                <label for="manage-remote-name" class="block text-sm leading-6 text-default">Remote Name</label>
                                <InfoTile v-if="editMode" class="ml-1"
                                    title="Name can have letters, numbers, underscore (_), hyphen (-), period (.), plus (+), asperand (@), and spaces. Cannot start with - or space, or end with space." />
                            </div>
                            <ExclamationCircleIcon v-if="remoteNameErrorTag" class="mt-1 w-5 h-5 text-danger" />
                        </div>
                        <input v-if="editMode" id="manage-remote-name" type="text" v-model="loadedEditableRemoteName" :class="[
                            'my-1 block w-full input-textlike bg-default text-default',
                            remoteNameErrorTag ? 'outline outline-1 outline-rose-500 dark:outline-rose-700' : ''
                        ]" placeholder="New Remote" title="" />
                        <input v-else id="manage-remote-name" disabled type="text" v-model="loadedEditableRemoteName"
                            class="my-1 block w-full input-textlike bg-default text-default" />
                    </div>
                    <div name="cloud-provider" v-if="Object.keys(cloudSyncProviders).length > 0">
                        <label for="manage-cloud-provider-selection" class="block text-sm leading-6 text-default">
                            Cloud Provider</label>
                        <select v-if="editMode" id="manage-cloud-provider-selection" v-model="loadedEditableRemoteProvider"
                            name="cloud-provider-selection"
                            class="text-default bg-default mt-1 block w-full input-textlike sm:text-sm sm:leading-6">
                            <option :value="undefined">Select Cloud Provider</option>
                            <option v-for="([key, provider], idx) in Object.entries(cloudSyncProviders)" :key="key"
                                :value="provider">
                                {{ provider.name }}
                            </option>
                        </select>
                        <select v-else id="manage-cloud-provider-selection" v-model="loadedEditableRemoteProvider"
                            name="cloud-provider-selection" disabled
                            class="text-default bg-default mt-1 block w-full input-textlike sm:text-sm sm:leading-6">
                            <option :value="loadedEditableRemoteProvider">
                                {{ loadedEditableRemoteProvider!.name }}
                            </option>
                        </select>
                    </div>
                    <div v-if="!editMode && selectedRemote.provider" class=grid grid-cols-2>
                        <div v-for="(parameter, key) in loadedEditableRemoteParams.value.parameters" :key="String(key)"
                            class="mt-1 text-default">
                            <label :for="String(key)" class="block text-sm font-medium text-default">{{ key }}</label>
                            <input disabled
                                v-if="parameter.type === 'string' && (loadedEditableRemoteProvider!.type !== 's3' || String(key) !== 'provider')"
                                type="text" v-model="parameter.value" :id="String(key)"
                                class="block w-full mt-1 input-textlike" :placeholder="parameter.defaultValue
                                    ? String(parameter.defaultValue)
                                    : 'Default is empty string'
                                    " />
                            <input disabled v-else-if="parameter.type === 'bool'" type="checkbox"
                                v-model="parameter.value" :id="String(key)"
                                class="-mt-1 w-4 h-4 text-success border-default rounded focus:ring-green-500" />

                            <input disabled v-else-if="parameter.type === 'int'" type="number" v-model="parameter.value"
                                :id="String(key)" class="block w-full mt-1 input-textlike"
                                :placeholder="parameter.defaultValue == '' ? 'Default is empty string' : `Default is '${parameter.defaultValue}'`" />

                            <select disabled v-else-if="parameter.type === 'select'" v-model="parameter.value"
                                :id="String(key)" class="block w-full mt-1 input-textlike">
                                <option v-for="option in parameter.allowedValues" :key="option" :value="option">
                                    {{ option }}
                                </option>
                            </select>

                            <textarea disabled v-else-if="parameter.type === 'object' && String(key) !== 'token'"
                                v-model="parameter.value" rows="4" :id="String(key)"
                                class="block w-full mt-1 input-textlike"
                                :placeholder='`Default is empty object`'></textarea>
                            <textarea disabled v-else-if="parameter.type === 'object' && String(key) === 'token'"
                                v-model="displayValue" rows="4" :id="String(key)"
                                class="block w-full mt-1 input-textlike"
                                :placeholder='`Default is empty object`'></textarea>
                        </div>
                    </div>
                    <div v-if="editMode && selectedRemote.provider" class="grid grid-cols-2">
                        <div v-if="loadedEditableRemoteParams.value.oAuthSupported" class="col-span-2 w-full mt-2">
                            <label for="use-oauth" class="block text-base leading-6 text-default mt-1 border-b-2 mb-2">
                                <b>Authenticate with OAuth 2.0</b> - <i class="text-sm">Enter credentials in next
                                    window</i>
                            </label>
                            <div class="button-group-row justify-between">
                                <button @click.stop="oAuthBtn(loadedEditableRemoteProvider! as CloudSyncProvider)"
                                    @mouseenter="handleMouseEnter('oauth-btn')" @mouseleave="handleMouseLeave('oauth-btn')"
                                    class="flex flex-row items-center text-center h-fit w-full mt-1 btn text-white"
                                    :style="getButtonStyles(isHovered('oauth-btn'), loadedEditableRemoteProvider! as CloudSyncProvider, undefined)">
                                    <span class="flex-grow text-center mt-0.5">
                                        Authenticate with {{ (loadedEditableRemoteProvider! as CloudSyncProvider).name
                                        }}
                                    </span>
                                    <div class="flex items-center justify-center h-6 w-6 bg-white rounded-full ml-2">
                                        <img :src="getProviderLogo(loadedEditableRemoteProvider! as CloudSyncProvider, undefined)"
                                            alt="provider-logo" class="inline-block w-4 h-4" />
                                    </div>
                                </button>
                                <button v-if="oAuthenticated" @click.stop="clearOAuthBtn()"
                                    class="flex flex-row items-center text-center h-fit w-full mt-1 btn btn-danger text-default">
                                    <span class="flex-grow text-center mt-0.5">
                                        Reset OAuth Data
                                    </span>
                                </button>
                                <button v-if="!oAuthenticated" @click.stop="clearOAuthBtn()" disabled
                                    class="flex flex-row items-center text-center h-fit w-full mt-1 btn btn-danger text-default">
                                    <span class="flex-grow text-center mt-0.5">
                                        Reset OAuth Data
                                    </span>
                                </button>
                            </div>

                        </div>
                        <div v-if="loadedEditableRemoteParams.value.oAuthSupported"
                            class="w-full col-span-2 text-default items-center mt-3 flex flex-row">
                            <div class="flex-grow text-left">
                                <a :href="privacyPolicyUrl" target="_blank" rel="noopener noreferrer"
                                    class="underline text-blue-500 hover:text-blue-700">
                                    Privacy Policy
                                </a>
                                <a :href="termsOfServiceUrl" target="_blank" rel="noopener noreferrer"
                                    class="ml-4 underline text-blue-500 hover:text-blue-700">
                                    Terms of Service
                                </a>
                            </div>
                        </div>
                        <div class="col-span-2 w-full mt-2">
                            <div class="block text-base leading-6 text-default border-b-2 mb-2">
                                <b>Manually Configure Parameters</b> - <i class="text-sm">Blank fields will be left out
                                    of
                                    config or set with defaults (if applicable)</i>
                            </div>

                            <!-- Token display for OAuth providers -->
                            <div v-if="loadedEditableRemoteParams.value.oAuthSupported" class="mt-1 text-default">
                                <label for="manage-remote-token" class="block text-sm font-medium text-default">token</label>
                                <textarea id="manage-remote-token" v-model="displayValue" rows="4"
                                    class="block w-full mt-1 input-textlike"
                                    :placeholder='`Automatically retrieved with OAuth. (Default is empty object)`'></textarea>
                            </div>

                            <!-- All rclone options rendered via RcloneOptionField -->
                            <div v-for="opt in dynamicBasicOptions" :key="'dyn-' + opt.name" class="mt-2 text-default">
                                <RcloneOptionField :option="opt" v-model="dynamicValues[opt.name]" />
                            </div>

                            <!-- Dynamic advanced options in a disclosure -->
                            <Disclosure v-if="dynamicAdvancedOptions.length > 0" as="div" v-slot="{ open }" class="col-span-2 mt-3">
                                <DisclosureButton class="bg-default w-full justify-start text-center rounded-md flex flex-row">
                                    <div class="m-1">
                                        <ChevronUpIcon class="h-6 w-6 text-default transition-all duration-200 transform"
                                            :class="{ 'rotate-90': !open, 'rotate-180': open }" />
                                    </div>
                                    <div class="ml-2 mt-1">
                                        <span class="text-sm text-default">Advanced Options ({{ dynamicAdvancedOptions.length }})</span>
                                    </div>
                                </DisclosureButton>
                                <DisclosurePanel>
                                    <div class="bg-default p-3 rounded-b-md -mt-1 grid grid-cols-2 gap-x-4">
                                        <div v-for="opt in dynamicAdvancedOptions" :key="'adv-' + opt.name" class="mt-2 text-default">
                                            <RcloneOptionField :option="opt" v-model="dynamicValues[opt.name]" />
                                        </div>
                                    </div>
                                </DisclosurePanel>
                            </Disclosure>
                        </div>
                    </div>
                </div>
            </div>
        </template>
        <template v-slot:footer>
            <div class="w-full flex flex-row gap-2 items-center">
                <!-- Cancel Button on the far left -->
                <button @click.stop="closeBtn()" id="close-manage-remotes-btn" name="close-manage-remotes-btn"
                    class="btn btn-danger h-fit flex-none">Close</button>

                <!-- Delete and Edit Buttons in the middle -->
                <div v-if="selectedRemote" class="flex flex-row gap-2 flex-grow justify-center">
                    <button id="delete-remote-btn" type="button" @click.stop="deleteRemoteBtn()"
                        class="btn btn-danger h-fit w-full">Delete Remote</button>
                    <button v-if="editMode" id="edit-remote-btn" type="button" @click.stop="editRemoteBtn()"
                        class="btn btn-secondary h-fit w-full">Cancel Edit</button>
                    <button v-if="!editMode" id="start-edit-remote-btn" type="button" @click.stop="editRemoteBtn()"
                        class="btn btn-secondary h-fit w-full">Edit Remote</button>
                </div>

                <!-- Save Button on the far right -->
                <div v-if="selectedRemote && editMode" class="flex-none">
                    <button v-if="saving" id="saving-remote-btn" type="button" class="btn btn-primary h-fit" disabled>
                        <svg aria-hidden="true" role="status"
                            class="inline w-4 h-4 mr-3 text-gray-200 animate-spin text-default" viewBox="0 0 100 101"
                            fill="none" xmlns="http://www.w3.org/2000/svg">
                            <path
                                d="M100 50.5908C100 78.2051 77.6142 100.591 50 100.591C22.3858 100.591 0 78.2051 0 50.5908C0 22.9766 22.3858 0.59082 50 0.59082C77.6142 0.59082 100 22.9766 100 50.5908ZM9.08144 50.5908C9.08144 73.1895 27.4013 91.5094 50 91.5094C72.5987 91.5094 90.9186 73.1895 90.9186 50.5908C90.9186 27.9921 72.5987 9.67226 50 9.67226C27.4013 9.67226 9.08144 27.9921 9.08144 50.5908Z"
                                fill="currentColor" />
                            <path
                                d="M93.9676 39.0409C96.393 38.4038 97.8624 35.9116 97.0079 33.5539C95.2932 28.8227 92.871 24.3692 89.8167 20.348C85.8452 15.1192 80.8826 10.7238 75.2124 7.41289C69.5422 4.10194 63.2754 1.94025 56.7698 1.05124C51.7666 0.367541 46.6976 0.446843 41.7345 1.27873C39.2613 1.69328 37.813 4.19778 38.4501 6.62326C39.0873 9.04874 41.5694 10.4717 44.0505 10.1071C47.8511 9.54855 51.7191 9.52689 55.5402 10.0491C60.8642 10.7766 65.9928 12.5457 70.6331 15.2552C75.2735 17.9648 79.3347 21.5619 82.5849 25.841C84.9175 28.9121 86.7997 32.2913 88.1811 35.8758C89.083 38.2158 91.5421 39.6781 93.9676 39.0409Z"
                                fill="text-success" />
                        </svg>
                        Saving...
                    </button>
                    <button v-if="!saving" id="save-remote-btn" class="btn btn-primary h-fit" @click="saveEditedRemoteBtn">
                        Save Changes
                    </button>
                </div>
            </div>
        </template>
    </Modal>
    <div v-if="showCloseConfirmation">
        <component :is="closeConfirmationComponent" @close="updateShowCloseConfirmation" dropboxAuthParams
            :showFlag="showCloseConfirmation" :title="'Cancel Edit Remote'"
            :message="'Are you sure? The currently edited remote configuration will be lost.'"
            :confirmYes="confirmCancel" :confirmNo="cancelCancel" :operation="'canceling'"
            :operating="cancelingManageRemotes" />
    </div>

    <div v-if="showDeleteRemotePrompt">
        <component :is="deleteRemoteDialog" @close="updateShowDeleteRemotePrompt" :showFlag="showDeleteRemotePrompt"
            :title="'Delete Remote'" :message="'Are you sure you want to delete this remote?'"
            :confirmYes="deleteRemoteYes" :confirmNo="deleteRemoteNo" :operating="deleting" :operation="'deleting'" />
    </div>
</template>
<script setup lang="ts">
import { inject, ref, Ref, watch, computed, reactive, onMounted, onUnmounted } from 'vue';
import { Disclosure, DisclosureButton, DisclosurePanel } from '@headlessui/vue';
import Modal from '../common/Modal.vue';
import { ExclamationCircleIcon, ChevronUpIcon } from '@heroicons/vue/24/outline';
import InfoTile from '../common/InfoTile.vue';
import RcloneOptionField from '../common/RcloneOptionField.vue';
import CustomLoadingSpinner from "../common/CustomLoadingSpinner.vue";
import { CloudAuthParameter, CloudSyncParameter, CloudSyncProvider, CloudSyncRemote, cloudSyncProviders, getButtonStyles, getProviderLogo } from "../../models/CloudSync";
import { pushNotification, Notification } from '@45drives/houston-common-ui';
import { injectWithCheck } from '../../composables/utility'
import { loadingInjectionKey, remoteManagerInjectionKey, rcloneRemotesInjectionKey, truncateTextInjectionKey } from '../../keys/injection-keys';
import { useRcloneProviders, type RcloneOption } from '../../composables/useRcloneProviders';

const truncateText = injectWithCheck(truncateTextInjectionKey, "truncateText not provided!");
const myRemoteManager = injectWithCheck(remoteManagerInjectionKey, "remote manager not provided!");
const existingRemotes = injectWithCheck(rcloneRemotesInjectionKey, "remotes not provided!");
const loading = injectWithCheck(loadingInjectionKey, "loading not provided!");

const emit = defineEmits(['close']);
const showManageRemotes = inject<Ref<boolean>>('show-manage-remotes')!;

const privacyPolicyUrl = ref('https://cloud-sync.45d.io/privacy');
const termsOfServiceUrl = ref('https://cloud-sync.45d.io/tos');

onMounted(async () => {
    await loadRemotes();
});

async function loadRemotes() {
    loading.value = true;
    await myRemoteManager.getRemotes();
    loading.value = false;
}

const selectedRemote = ref<CloudSyncRemote>();
const loadedEditableRemoteName = ref<string>();
const loadedEditableRemoteProvider = ref<CloudSyncProvider>();
const loadedEditableRemoteParams = reactive<any>({});
const editMode = ref(false);

watch(selectedRemote, (newlySelectedRemote) => {
    if (newlySelectedRemote) {
        populateValues(newlySelectedRemote);
    }
});

watch(loadedEditableRemoteProvider, (newlySelectedProvider) => {
    if (newlySelectedProvider) {
        resetProviderParams(newlySelectedProvider);
    }
});

function resetProviderParams(newSelection) {
    if (newSelection !== selectedRemote.value!.provider) {
        pushNotification(new Notification('Provider Changed', `Cloud provider has been changed, parameters have been reset.`, 'warning', 6000));
        loadedEditableRemoteParams.value = JSON.parse(JSON.stringify(newSelection!.providerParams));
    } 
}

function clearValues() {
    loadedEditableRemoteName.value = '';
    loadedEditableRemoteProvider.value = undefined;
    loadedEditableRemoteParams.value = {};
    Object.keys(dynamicValues).forEach((key) => delete dynamicValues[key]);
}

function populateValues(selectedRemote: CloudSyncRemote) {
    clearValues();
    loadedEditableRemoteName.value = selectedRemote.name;
    loadedEditableRemoteProvider.value = selectedRemote.provider;

    if (selectedRemote && selectedRemote.authParams) {
        loadedEditableRemoteParams.value = JSON.parse(JSON.stringify(selectedRemote.authParams));
    } else {
        console.error("authParams is undefined in selectedRemote");
    }

    // Initialize dynamic values: use existing remote values where present, otherwise empty.
    // Do NOT pre-populate rclone defaults — rclone applies them internally.
    // Writing defaults to rclone.conf can cause parse errors and scope conflicts.
    const typeKey = getRcloneTypeKey(selectedRemote.provider);
    const sub = getSubProvider(selectedRemote.provider);
    if (typeKey) {
        const allOpts = rcloneProviders.getProviderOptions(typeKey, sub);
        const existingParams = selectedRemote.authParams?.parameters ?? {};
        for (const opt of allOpts) {
            if (opt.name === 'token' || opt.name === 'provider') continue;
            // Only carry forward values that actually exist in the current remote config
            const existing = existingParams[opt.name];
            if (existing !== undefined && existing.value !== undefined) {
                dynamicValues[opt.name] = existing.value;
            } else {
                dynamicValues[opt.name] = opt.type === 'bool' ? false : '';
            }
        }
    }
}

const remoteNameErrorTag = ref('');
const saving = ref(false);
const oAuthenticated = ref(false);

const errorList = ref<string[]>([]);

// Dynamic rclone provider options
const rcloneProviders = useRcloneProviders();
const dynamicValues = reactive<Record<string, any>>({});

onMounted(async () => {
    rcloneProviders.load();
});

// Map CloudSync.ts type values to rclone's actual Prefix keys
const typeToRclonePrefix: Record<string, string> = {
    'google cloud storage': 'gcs',
};

function getRcloneTypeKey(provider: CloudSyncProvider | undefined): string {
    if (!provider) return '';
    if (provider.type === 's3') return 's3';
    return typeToRclonePrefix[provider.type] ?? provider.type;
}

function getSubProvider(provider: CloudSyncProvider | undefined): string | undefined {
    if (!provider || provider.type !== 's3') return undefined;
    return provider.providerParams.parameters.provider?.value as string | undefined;
}

// Hidden fields handled specially (token via OAuth, provider set by selection)
const hiddenFields = new Set(['token', 'provider']);

const dynamicBasicOptions = computed<RcloneOption[]>(() => {
    const typeKey = getRcloneTypeKey(loadedEditableRemoteProvider.value);
    if (!typeKey) return [];
    const sub = getSubProvider(loadedEditableRemoteProvider.value);
    return rcloneProviders.getBasicOptions(typeKey, sub)
        .filter(o => !hiddenFields.has(o.name));
});

const dynamicAdvancedOptions = computed<RcloneOption[]>(() => {
    const typeKey = getRcloneTypeKey(loadedEditableRemoteProvider.value);
    if (!typeKey) return [];
    const sub = getSubProvider(loadedEditableRemoteProvider.value);
    return rcloneProviders.getAdvancedOptions(typeKey, sub)
        .filter(o => !hiddenFields.has(o.name));
});

const closeModal = () => {
    editMode.value = false;
    showManageRemotes.value = false;
    emit('close');
}

const cancelingManageRemotes = ref(false);
const showCloseConfirmation = ref(false);
const closeConfirmationComponent = ref();

/* Generic loading function for Confirmation Dialogs */
async function loadConfirmationDialog(dialogRef) {
    const module = await import('../common/ConfirmationDialog.vue');
    dialogRef.value = module.default;
}

const closeBtn = async () => {
    if (selectedRemote.value && editMode.value) {
        await loadConfirmationDialog(closeConfirmationComponent);
        showCloseConfirmation.value = true;
    } else {
        closeModal();
    }
};

const updateShowCloseConfirmation = (newVal) => {
    showCloseConfirmation.value = newVal;
}

const confirmCancel: ConfirmationCallback = async () => {
    closeModal();
}

const cancelCancel: ConfirmationCallback = async () => {
    updateShowCloseConfirmation(false);
}

function selectRemoteBtn(remote) {
    editMode.value = false
    selectedRemote.value = remote;
}

function editRemoteBtn() {
    editMode.value = !editMode.value;
}

const hasChanges = ref(false);

function checkForChanges() {
    // Check if the name or provider has changed
    if (
        loadedEditableRemoteName.value !== selectedRemote.value?.name ||
        loadedEditableRemoteProvider.value?.type !== selectedRemote.value?.provider?.type
    ) {
        hasChanges.value = true;
        return;
    }

    // Check if any parameter values have changed (static params like token)
    for (const [key, parameter] of Object.entries(loadedEditableRemoteParams.value.parameters as Record<string, CloudSyncParameter>)) {
        const originalParameter = selectedRemote.value?.authParams.parameters[key];

        if (!originalParameter || parameter.value !== originalParameter.value) {
            hasChanges.value = true;
            return;
        }
    }

    // Check if any dynamic values have changed from their initialized values
    const existingParams = selectedRemote.value?.authParams?.parameters ?? {};
    for (const [key, value] of Object.entries(dynamicValues)) {
        const existing = existingParams[key];
        const originalValue = existing?.value;
        if (value !== originalValue && !(value === '' && originalValue === undefined)) {
            hasChanges.value = true;
            return;
        }
    }

    // If no changes were found, set hasChanges to false
    hasChanges.value = false;
}


watch([loadedEditableRemoteName, loadedEditableRemoteProvider, loadedEditableRemoteParams, dynamicValues], checkForChanges, { deep: true });

async function saveEditedRemoteBtn() {
    if (!hasChanges.value) {
        pushNotification(
            new Notification(
                'No Changes Detected',
                `No fields have been changed, save not completed.`,
                'info',
                6000
            )
        );
        return;
    }

    saving.value = true;

    try {
        const oldName = selectedRemote.value!.name;
        const newName = loadedEditableRemoteName.value!;
        const newType = loadedEditableRemoteProvider.value!.type;

        // Merge dynamic rclone values into the params before saving
        const paramsToSave = JSON.parse(JSON.stringify(loadedEditableRemoteParams.value));
        if (paramsToSave && paramsToSave.parameters) {
            for (const [key, value] of Object.entries(dynamicValues)) {
                if (value !== null && value !== undefined && value !== '' && value !== false) {
                    paramsToSave.parameters[key] = { value, type: typeof value === 'boolean' ? 'bool' : 'string' };
                }
            }
        }

        // Send exactly what you were sending before
        await myRemoteManager.editRemote(
            oldName,
            newName,
            newType,
            paramsToSave!
        );

        // Reload remotes from rclone.conf (now containing merged client_id/secret)
        await loadRemotes(); // <= important: await this

        // Re-select the updated remote from the freshly loaded list
        const updatedRemote = await myRemoteManager.getRemoteByName(newName);
        if (updatedRemote) {
            // This change triggers your watcher on `selectedRemote`
            // which calls `populateValues(updatedRemote)`
            selectedRemote.value = updatedRemote;
        }

        pushNotification(
            new Notification(
                'Remote Updated',
                `Remote changes have been saved successfully.`,
                'success',
                6000
            )
        );

        editMode.value = false;
    } catch (err) {
        console.error('Error saving edited remote:', err);
        pushNotification(
            new Notification(
                'Error',
                `Failed to save remote changes.`,
                'error',
                6000
            )
        );
    } finally {
        saving.value = false;
    }
}

function deleteRemoteBtn() {
    showDeleteRemoteDialog();
}

const showDeleteRemotePrompt = ref(false);
const deleteRemoteDialog = ref();
const deleting = ref(false);

async function showDeleteRemoteDialog() {
    await loadConfirmationDialog(deleteRemoteDialog);
    showDeleteRemotePrompt.value = true;
}

const deleteRemoteYes: ConfirmationCallback = async () => {
    deleting.value = true;
    const remoteName = selectedRemote.value!.name;
    await myRemoteManager.deleteRemote(remoteName);
    loading.value = true;
    await myRemoteManager.getRemotes();
    pushNotification(new Notification('Remote Deleted', `Remote ${remoteName} has been deleted successfully.`, 'success', 6000));
    loading.value = false;
    // clearValues();
    editMode.value = false;
    selectedRemote.value = undefined;
    deleting.value = false;
    updateShowDeleteRemotePrompt(false);
}

const deleteRemoteNo: ConfirmationCallback = async () => {
    updateShowDeleteRemotePrompt(false);
}
const updateShowDeleteRemotePrompt = (newVal) => {
    showDeleteRemotePrompt.value = newVal;
}

function clearOAuthBtn() {
    oAuthenticated.value = false;
    loadedEditableRemoteParams.token = "";
}

// Computed property with token existence check
const displayValue = computed({
    get: () => {
        if (loadedEditableRemoteProvider.value) {
            let token = loadedEditableRemoteParams.value.parameters.token.value;

            if (!token) {
                return '';
            }

            if (typeof token === 'string') {
                try {
                    // Try to parse the string as JSON
                    token = JSON.parse(token);
                } catch (error) {
                    return token;
                }
            }

            if (typeof token === 'object') {
                const jsonString = JSON.stringify(token, null, 2);
                return jsonString;
            } else {
                return token;
            }
        }
    },
    set: (newValue: string) => {
        if (loadedEditableRemoteProvider.value) {

            try {
                // Try to parse the new value as JSON
                const parsedValue = JSON.parse(newValue);
                loadedEditableRemoteParams.value.parameters.token.value = parsedValue;
            } catch (error) {
                loadedEditableRemoteParams.value.parameters.token.value = newValue;
            }
        }
    }
});


const accessToken = ref<string | null>(null);
const refreshToken = ref<string | null>(null);
const userId = ref<string | null>(null);
const tokenExpiry = ref<string | null>(null);

let activeManageOAuthHandler: ((event: MessageEvent) => void) | null = null;

onUnmounted(() => {
    if (activeManageOAuthHandler) {
        window.removeEventListener('message', activeManageOAuthHandler);
        activeManageOAuthHandler = null;
    }
});

function oAuthBtn(selectedProvider: CloudSyncProvider) {
    try {
        let providerAuthUrlSuffix;

        switch (selectedProvider.type) {
            case 'dropbox':
                providerAuthUrlSuffix = 'dropbox';
                break;
            case 'drive':
                providerAuthUrlSuffix = 'drive';
                break;
            case 'google cloud storage':
                providerAuthUrlSuffix = 'cloud';
                break;
            default:
                providerAuthUrlSuffix = '';
                break;

        }
        if (!providerAuthUrlSuffix) return;

        if (activeManageOAuthHandler) {
            window.removeEventListener('message', activeManageOAuthHandler);
            activeManageOAuthHandler = null;
        }

        const middlewareUrl = `https://cloud-sync.45d.io/auth/${providerAuthUrlSuffix}`;
        const authWindow = window.open(middlewareUrl, '_blank', 'width=500,height=900');

        if (!authWindow) {
            throw new Error('Failed to open authentication window. Please check your popup settings.');
        }

        const handleAuthMessage = async (event: MessageEvent) => {
            try {
                if (event.origin !== 'https://cloud-sync.45d.io' || event.source !== authWindow) return;

                const { accessToken: token, refreshToken: refresh, userId: id } = event.data || {};

                // Log the received token data

                if (token && refresh && id) {
                    accessToken.value = token;
                    refreshToken.value = refresh;
                    userId.value = id;

                    const expiry = await getTokenExpiry();
                    if (expiry) {
                        tokenExpiry.value = expiry;
                    }

                    const fullToken = {
                        "access_token": accessToken.value,
                        "expiry": tokenExpiry.value,
                        "refresh_token": refreshToken.value
                    };

                    // Log the assembled full token

                    oAuthenticated.value = true;
                    loadedEditableRemoteParams.value.parameters.token.value = JSON.stringify(fullToken);

                    pushNotification(new Notification('Authentication Successful', `Token updated successfully`, 'success', 6000));

                    // Remove the event listener after it has been handled
                    window.removeEventListener('message', handleAuthMessage);
                    activeManageOAuthHandler = null;
                } else {
                    throw new Error('Authentication failed. Token data is missing or incomplete.');
                }
            } catch (error: any) {
                console.error('Error during authentication:', error);
                oAuthenticated.value = false;
                pushNotification(new Notification('Authentication Failed', `${error.message}`, 'error', 6000));
            }
        };

        // Attach the event listener once
        activeManageOAuthHandler = handleAuthMessage;
        window.addEventListener('message', handleAuthMessage);
    } catch (error: any) {
        console.error('Error initializing OAuth:', error);
        pushNotification(new Notification('Authentication Error', `${error.message}`, 'error', 6000));
    }
}

async function getTokenExpiry(): Promise<string> {
    // Assume a standard 1-hour lifespan for Google access tokens
    const currentTime = new Date();
    return new Date(currentTime.getTime() + 3600 * 1000).toISOString();
}

const hoverStates = reactive({});

function handleMouseEnter(remoteName) {
    hoverStates[remoteName] = true;
}

function handleMouseLeave(remoteName) {
    hoverStates[remoteName] = false;
}

function isHovered(remoteName) {
    return hoverStates[remoteName] || false; // Default to false if undefined
}

</script>