import type { Placement } from "./placement";

export interface SessionMetadata {
    mode?: never;
    pageCount: number;
    documentName: string;
    initialPlacements: Placement[];
    defaultSignatureWidth: number;
}

interface BatchItem {
    id: string;
    position: number;
    documentName: string;
    pageCount: number;
    initialPlacements: Placement[];
    notice: string | null;
    error: string | null;
}

interface BatchSummaryItem {
    id: string;
    documentName: string;
    status: "saved" | "skipped" | "failed" | "not_reviewed";
    reason: string | null;
}

export interface BatchView {
    mode: "batch";
    total: number;
    defaultSignatureWidth: number;
    item: BatchItem | null;
    summary: BatchSummaryItem[] | null;
}

export class ReviewRequestError extends Error {
    constructor(readonly status: number) {
        super(`Request failed (${status})`);
    }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
    const response = await fetch(url, {
        ...init,
        cache: "no-store",
        credentials: "same-origin",
    });
    if (!response.ok) {
        throw new ReviewRequestError(response.status);
    }
    return (await response.json()) as T;
}

export function getSession(): Promise<SessionMetadata | BatchView> {
    return request<SessionMetadata | BatchView>("/api/session");
}

export async function getSignatureAspect(): Promise<number> {
    const image = new Image();
    image.src = "/api/signature";
    await image.decode();
    if (image.naturalWidth <= 0 || image.naturalHeight <= 0) {
        throw new Error("Signature image has invalid dimensions");
    }
    return image.naturalWidth / image.naturalHeight;
}

export async function savePlacements(placements: Placement[]): Promise<void> {
    const result = await request<{ ok: boolean }>("/api/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ placements }),
    });
    if (result.ok !== true) {
        throw new Error("Save was not confirmed");
    }
}

export function decideBatchItem(itemId: string, placements?: Placement[]): Promise<BatchView> {
    return request<BatchView>(placements === undefined ? "/api/skip" : "/api/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ itemId, placements }),
    });
}
