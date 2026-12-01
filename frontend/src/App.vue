<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import {
    decideBatchItem,
    getSession,
    getSignatureAspect,
    ReviewRequestError,
    savePlacements,
    type BatchView,
} from "./api";
import PdfDocument from "./components/PdfDocument.vue";
import SignatureContextMenu from "./components/SignatureContextMenu.vue";
import {
    addPlacement,
    aspectMismatchedPlacementPages,
    initializePlacements,
    isPlacementStateValid,
    movePlacement,
    removePlacement,
    removeSelectedPlacement,
    resizePlacement,
    selectPlacement,
    serializedPlacements,
    type NormalizedPoint,
    type PageSize,
    type Placement,
    type PlacementState,
} from "./placement";

interface ContextMenuState {
    id: number;
    x: number;
    y: number;
}

const state = ref<PlacementState>(initializePlacements([]));
const pageCount = ref(0);
const documentName = ref("");
const placementWidth = ref(0);
const imageAspect = ref(0);
const pageSizes = ref(new Map<number, PageSize>());
const ready = ref(false);
const placeMode = ref(false);
const saving = ref(false);
const saved = ref(false);
const errorMessage = ref("");
const contextMenu = ref<ContextMenuState | null>(null);
const batch = ref<BatchView | null>(null);
const batchStopped = ref(false);
const batchRenderFailed = ref(false);
const batchItem = computed(() => batch.value?.item ?? null);
const documentUrl = computed(() =>
    batchItem.value === null
        ? undefined
        : `/api/document?${new URLSearchParams({ item_id: batchItem.value.id })}`,
);
const statusLabels = {
    saved: "Saved",
    skipped: "Skipped",
    failed: "Failed",
    not_reviewed: "Not reviewed",
};

const canSave = computed(
    () =>
        ready.value &&
        !saving.value &&
        !saved.value &&
        !batchStopped.value &&
        !batchRenderFailed.value &&
        isPlacementStateValid(
            state.value,
            pageCount.value,
            pageSizes.value,
            imageAspect.value,
        ),
);

const saveDisabledReason = computed(() => {
    if (errorMessage.value || saving.value || saved.value) {
        return "";
    }
    if (!ready.value) {
        return "Loading review session.";
    }
    if (state.value.placements.length === 0) {
        return "Add a signature to enable Save.";
    }
    if (pageSizes.value.size < pageCount.value) {
        return "Loading page measurements before Save can be enabled.";
    }
    const affectedPages = aspectMismatchedPlacementPages(
        state.value,
        pageSizes.value,
        imageAspect.value,
    );
    if (affectedPages.length > 0) {
        const pages = affectedPages.map((page) => `page ${page}`).join(", ");
        return `Signatures on ${pages} do not match the current image shape. Resize or remove them to enable Save.`;
    }
    return canSave.value ? "" : "Correct or remove invalid signatures to enable Save.";
});

function reportSessionError(): void {
    errorMessage.value = "Unable to load the review session.";
}

function reportDocumentError(source: "document" | "page", _error: unknown): void {
    batchRenderFailed.value = batch.value !== null;
    errorMessage.value =
        source === "document"
            ? "Unable to load the PDF document."
            : "Unable to render a PDF page.";
}

function onPageReady(page: number, size: PageSize): void {
    pageSizes.value = new Map(pageSizes.value).set(page, size);
}

function onPageClick(page: number, point: NormalizedPoint, size: PageSize): void {
    if (!placeMode.value) {
        return;
    }
    state.value = addPlacement(
        state.value,
        page,
        point,
        placementWidth.value,
        size,
        imageAspect.value,
    );
    placeMode.value = false;
    saved.value = false;
}

function onMove(id: number, x: number, y: number): void {
    state.value = movePlacement(state.value, id, x, y);
    saved.value = false;
}

function onResize(id: number, width: number, page: PageSize): void {
    state.value = resizePlacement(state.value, id, width, page, imageAspect.value);
    const placement = state.value.placements.find((candidate) => candidate.id === id);
    if (placement !== undefined) {
        placementWidth.value = placement.width;
    }
    saved.value = false;
}

function onSelect(id: number | null): void {
    state.value = selectPlacement(state.value, id);
    contextMenu.value = null;
}

function openContextMenu(id: number, clientX: number, clientY: number): void {
    state.value = selectPlacement(state.value, id);
    contextMenu.value = {
        id,
        x: Math.max(8, Math.min(clientX, window.innerWidth - 184)),
        y: Math.max(8, Math.min(clientY, window.innerHeight - 56)),
    };
}

function removeFromContextMenu(): void {
    if (contextMenu.value === null) {
        return;
    }
    state.value = removePlacement(state.value, contextMenu.value.id);
    contextMenu.value = null;
    saved.value = false;
}

function onKeyDown(event: KeyboardEvent): void {
    if (batch.value !== null && saving.value) {
        return;
    }
    if (event.key === "Escape") {
        contextMenu.value = null;
        placeMode.value = false;
        return;
    }
    if (event.key === "Delete" && state.value.selectedId !== null) {
        event.preventDefault();
        state.value = removeSelectedPlacement(state.value);
        contextMenu.value = null;
        saved.value = false;
    }
}

function preventRepeatedAction(event: KeyboardEvent): void {
    if (batch.value !== null && event.repeat && event.key === "Enter") {
        event.preventDefault();
    }
}

function applyBatchView(view: BatchView): void {
    batch.value = view;
    const item = view.item;
    documentName.value = item?.documentName ?? "";
    document.title = item === null
        ? "Batch summary - PDF signoff"
        : `${item.documentName} - PDF signoff`;
    pageCount.value = item?.pageCount ?? 0;
    placementWidth.value = view.defaultSignatureWidth;
    state.value = initializePlacements(item?.initialPlacements ?? []);
    pageSizes.value = new Map();
    placeMode.value = false;
    contextMenu.value = null;
    batchRenderFailed.value = false;
    errorMessage.value = "";
    ready.value = item !== null && item.error === null && imageAspect.value > 0;
    if (item !== null && item.error === null && !ready.value) {
        errorMessage.value = "Unable to load the signature image.";
    }
    window.scrollTo(0, 0);
}

async function batchAction(event: MouseEvent, placements?: Placement[]): Promise<void> {
    const item = batchItem.value;
    if (item === null || saving.value || batchStopped.value || event.detail > 1) {
        return;
    }
    saving.value = true;
    errorMessage.value = "";
    try {
        applyBatchView(await decideBatchItem(item.id, placements));
    } catch (error) {
        if (error instanceof ReviewRequestError && error.status === 422) {
            errorMessage.value = "Save failed. Check the placements and try again.";
        } else if (error instanceof ReviewRequestError && error.status === 500) {
            batchStopped.value = true;
            errorMessage.value = "Batch stopped. Check the batch result before proceeding.";
        } else {
            // A stale tab or a lost response must reacquire the server's item
            // before it can perform another action.
            try {
                const session = await getSession();
                if (session.mode !== "batch") {
                    throw new Error("Batch session unavailable");
                }
                if (session.item?.id !== item.id || session.item?.error) {
                    applyBatchView(session);
                } else {
                    errorMessage.value = "The action was not confirmed. Try again.";
                }
            } catch {
                batchStopped.value = true;
                errorMessage.value = "The action was not confirmed. Reload to check the review session.";
            }
        }
    } finally {
        saving.value = false;
    }
}

async function save(event: MouseEvent): Promise<void> {
    if (!canSave.value) {
        return;
    }
    if (batch.value !== null) {
        await batchAction(event, serializedPlacements(state.value));
        return;
    }
    saving.value = true;
    errorMessage.value = "";
    try {
        await savePlacements(serializedPlacements(state.value));
        saved.value = true;
        placeMode.value = false;
        contextMenu.value = null;
    } catch (_error) {
        errorMessage.value = "Save failed. Placements were not changed.";
    } finally {
        saving.value = false;
    }
}

onMounted(async () => {
    window.addEventListener("keydown", onKeyDown);
    try {
        const [session, aspect] = await Promise.all([
            getSession(),
            getSignatureAspect().catch(() => 0),
        ]);
        imageAspect.value = aspect;
        if (session.mode === "batch") {
            applyBatchView(session);
            return;
        }
        if (aspect === 0) {
            reportSessionError();
            return;
        }
        pageCount.value = session.pageCount;
        documentName.value = session.documentName;
        document.title = `${session.documentName} - PDF signoff`;
        placementWidth.value = session.defaultSignatureWidth;
        state.value = initializePlacements(session.initialPlacements);
        ready.value = true;
    } catch {
        reportSessionError();
    }
});

onBeforeUnmount(() => {
    window.removeEventListener("keydown", onKeyDown);
});
</script>

<template>
    <div class="app-shell">
        <main v-if="batch?.summary" class="batch-summary">
            <h1>Batch review complete</h1>
            <ol>
                <li v-for="item in batch.summary" :key="item.id">
                    {{ item.documentName }} — <strong>{{ statusLabels[item.status] }}</strong>
                    <span v-if="item.reason">: {{ item.reason }}</span>
                </li>
            </ol>
        </main>
        <template v-else>
            <header class="toolbar" :class="{ 'batch-toolbar': batch }" aria-label="Document actions">
                <button
                    type="button"
                    class="place-button"
                    :class="{ active: placeMode }"
                    :disabled="!ready || saving || saved || batchStopped"
                    :aria-pressed="placeMode"
                    @click="placeMode = !placeMode"
                >
                    Place signature
                </button>
                <div class="toolbar-details">
                    <p class="document-name" :title="documentName">{{ documentName }}</p>
                    <p v-if="batchItem" class="batch-progress">
                        {{ batchItem.position }} of {{ batch?.total }}
                    </p>
                    <p class="status" aria-live="polite">
                        <span v-if="errorMessage" class="error">{{ errorMessage }}</span>
                        <span v-else-if="saved" class="saved">Saved</span>
                        <span v-else-if="saving">Saving</span>
                        <span v-else-if="!batchItem?.error && saveDisabledReason" class="error">
                            {{ saveDisabledReason }}
                        </span>
                        <span v-else-if="placeMode">Click a page to place</span>
                    </p>
                </div>
                <div class="review-actions" :key="batchItem?.id" @keydown="preventRepeatedAction">
                    <button
                        v-if="batchItem"
                        type="button"
                        :disabled="saving || batchStopped"
                        @click="batchAction($event)"
                    >
                        {{ batchItem.error ? "Continue" : "Skip" }}
                    </button>
                    <button
                        v-if="!batchItem?.error"
                        type="button"
                        class="save-button"
                        :disabled="!canSave"
                        @click="save"
                    >
                        {{ batch ? "Save & Next" : "Save" }}
                    </button>
                </div>
            </header>

            <p v-if="batchItem?.error || batchItem?.notice" class="batch-message" role="status">
                {{ batchItem.error ?? batchItem.notice }}
            </p>
            <PdfDocument
                v-if="ready"
                :key="batchItem?.id"
                :inert="batch !== null && saving"
                :document-url="documentUrl"
                :image-aspect="imageAspect"
                :page-count="pageCount"
                :place-mode="placeMode"
                :placement-width="placementWidth"
                :placements="state.placements"
                :selected-id="state.selectedId"
                @context="openContextMenu"
                @error="reportDocumentError"
                @move="onMove"
                @page-click="onPageClick"
                @page-ready="onPageReady"
                @resize="onResize"
                @select="onSelect"
            />
            <main v-else-if="!batch || (!batchItem?.error && !errorMessage)" class="document">
                <div class="loading-page" aria-label="Loading review session" />
            </main>

            <SignatureContextMenu
                v-if="contextMenu"
                :x="contextMenu.x"
                :y="contextMenu.y"
                @close="contextMenu = null"
                @remove="removeFromContextMenu"
            />
        </template>
    </div>
</template>
