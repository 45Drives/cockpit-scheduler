<template>
	<TransitionRoot as="template" :show="open">
	  <Dialog as="div" class="fixed inset-0 z-10 overflow-y-auto" @close="props.closeOnBackgroundClick && requestClose()" @keydown.esc.stop.prevent="requestClose" :initialFocus="closeButtonRef">
		<TransitionChild as="template" enter="ease-out duration-300" enter-from="opacity-0" enter-to="opacity-100" leave="ease-in duration-200" leave-from="opacity-100" leave-to="opacity-0">
		  <div class="fixed inset-0 bg-gray-500 bg-opacity-75 transition-opacity" />
		</TransitionChild>
  
		<div class="fixed inset-0 z-10 overflow-y-auto">
		  <div :class="['flex', props.marginTop, 'items-start', 'justify-center', 'p-4', 'text-center']">
			<TransitionChild as="template" enter="ease-out duration-300" enter-from="opacity-0 translate-y-4 sm:translate-y-0 sm:scale-95" enter-to="opacity-100 translate-y-0 sm:scale-100" leave="ease-in duration-200" leave-from="opacity-100 translate-y-0 sm:scale-100" leave-to="opacity-0 translate-y-4 sm:translate-y-0 sm:scale-95">
			  <DialogPanel :class="[props.width, props.minWidth, (props.height ? props.height : 'h-fit'), (props.minHeight ? props.minHeight : 'min-h-96'), 'scheduler-dialog', 'relative', 'overflow-visible', 'rounded-lg', 'bg-default', 'px-4', 'pb-4', 'pt-5', 'text-left', 'shadow-xl', 'transition-all']">
				
				<div class="absolute right-0 top-0 pr-4 pt-4">
				  <button ref="closeButtonRef" type="button" class="rounded-md bg-default text-default" @click="requestClose">
					<span class="sr-only">Close</span>
					<XMarkIcon class="h-5 w-5" aria-hidden="true" />
				  </button>
				</div>
  
				<div class="sm:flex items-center">
				  <div class="w-full mt-3 text-left sm:mt-0">
					
					<DialogTitle as="h3" class="text-base font-semibold leading-6 text-default pr-8" tabindex="-1">
					  <slot name="title"/>
					</DialogTitle>
					<div class="mt-2 w-full">
					  <div class="text-sm text-muted">
						<slot name="content"/>
					  </div>
					</div>

				  </div>
				</div>
				<div class="w-full mt-5 sm:mt-4 sm:flex sm:flex-row-reverse">
				  <slot name="footer"/>
				</div>
				
			  </DialogPanel>
			</TransitionChild>
		  </div>
		</div>
  
	  </Dialog>
	</TransitionRoot>
  </template>
  
  <script setup lang="ts">
  import { computed, ref, defineProps, onUnmounted, nextTick } from 'vue'
  import { Dialog, DialogPanel, DialogTitle, TransitionChild, TransitionRoot } from '@headlessui/vue'
  import { XMarkIcon } from '@heroicons/vue/24/outline'
  
  interface ModalProps {
	isOpen: boolean;
	marginTop: string;
	width: string;
	minWidth: string;
	height?: string;
	minHeight?: string;
	closeOnBackgroundClick: boolean;
	closeConfirm?: () => Promise<void>;
  }
  
  const props = defineProps<ModalProps>();
  
  const open = computed(() => props.isOpen);
  const returnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  onUnmounted(() => {
    nextTick(() => {
      if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
    });
  });
  const requestClose = () => props.closeConfirm ? props.closeConfirm() : closeModal();
  const closeModal = () => {
	  emit('close');
  }
  
  const emit = defineEmits(['close']);
  const closeButtonRef = ref<HTMLElement | null>(null);
  
  </script>
  <style scoped>
  .scheduler-dialog {
    container-type: inline-size;
    max-width: 100%;
    min-width: 0;
  }
  </style>
  