import { defineStore } from 'pinia'

const SAFE_CLIENT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

function sanitizeClientId(raw: string | null): string {
    if (!raw) return '';
    const trimmed = raw.trim();
    if (!SAFE_CLIENT_ID_RE.test(trimmed) || trimmed.includes('..')) return '';
    return trimmed;
}

export const useClientContextStore = defineStore('clientCtx', {
    state: () => ({ clientId: '' as string }),
    actions: {
        hydrateFromUrl() {
            try {
                const url = new URL(window.location.href)
                // A) if someone ever moves ? before #
                const fromSearch = sanitizeClientId(url.searchParams.get('client_id'))
                if (fromSearch) { this.clientId = fromSearch; return }

                // B) hash-router form: #/path?client_id=...
                const hash = url.hash || ''
                const i = hash.indexOf('?')
                if (i !== -1) {
                    const hp = new URLSearchParams(hash.slice(i + 1))
                    const fromHash = sanitizeClientId(hp.get('client_id'))
                    if (fromHash) { this.clientId = fromHash; return }
                }
            } catch {/* noop */ }
        }
    }
})