import type {
  TutorialCategory,
  TutorialBook,
  TutorialBookDetail,
  TutorialSection,
  TutorialSectionDetail,
  TutorialFigure,
  BoardPayload,
} from '../types/tutorial';
import type { OgsCourseIndex, OgsStep } from '../types/ogsCourse';
import { OGS_TEST_API_BASE, OGS_VIDEO_MANIFEST_URL, parseOgsVideoManifest } from '../types/ogsVideo';
import { apiFetch, resolveApiUrl } from '../utils/apiBase';

// kiosk/board builds talk to the board-mode read-only proxy (/board/tutorials/*,
// which forwards to the remote catalog + 302s assets to the public media gateway);
// the full/galaxy build hits the tutorial service directly. Mirrors live.ts:17.
const BASE = __KIOSK_2D_ONLY__ ? '/api/v1/board/tutorials' : '/api/v1/tutorials';
// The isolated TEST preview uses the direct read router. Keep writes on BASE.
const READ_BASE = OGS_TEST_API_BASE ?? BASE;

async function apiGet<T>(path: string): Promise<T> {
  const resp = OGS_TEST_API_BASE
    ? await apiFetch(`${READ_BASE}${path}`, { credentials: 'omit', referrerPolicy: 'no-referrer' })
    : await apiFetch(`${READ_BASE}${path}`);
  if (!resp.ok) throw new Error(`Tutorial API ${resp.status}: ${await resp.text()}`);
  return resp.json() as Promise<T>;
}

async function apiPut<T>(path: string, body: unknown, token?: string): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const resp = await apiFetch(`${BASE}${path}`, {
    method: 'PUT',
    headers,
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`Tutorial API ${resp.status}: ${await resp.text()}`);
  return resp.json() as Promise<T>;
}

async function apiPost<T>(path: string, body: unknown, token?: string): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const resp = await apiFetch(`${BASE}${path}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(`Tutorial API ${resp.status}: ${await resp.text()}`);
  return resp.json() as Promise<T>;
}

export const TutorialAPI = {
  // Public OGS course
  getOgsCourse: (lang = 'zh-cn'): Promise<OgsCourseIndex> =>
    apiGet(`/ogs-course?lang=${encodeURIComponent(lang)}`),
  getOgsStep: (page: number, lang = 'zh-cn'): Promise<OgsStep> =>
    apiGet(`/ogs-course/steps/${page}?lang=${encodeURIComponent(lang)}`),

  // Categories
  getCategories: (): Promise<TutorialCategory[]> => apiGet('/categories'),

  // Books
  getBooks: (category: string): Promise<TutorialBook[]> =>
    apiGet(`/categories/${encodeURIComponent(category)}/books`),
  getBook: (bookId: number): Promise<TutorialBookDetail> => apiGet(`/books/${bookId}`),

  // Sections
  getSections: (chapterId: number): Promise<TutorialSection[]> =>
    apiGet(`/chapters/${chapterId}/sections`),
  getSection: (sectionId: number): Promise<TutorialSectionDetail> =>
    apiGet(`/sections/${sectionId}`),

  // Figures
  getFigure: (figureId: number): Promise<TutorialFigure> => apiGet(`/figures/${figureId}`),
  saveBoardPayload: (figureId: number, payload: BoardPayload, token?: string, expectedUpdatedAt?: string): Promise<TutorialFigure> =>
    apiPut(`/figures/${figureId}/board`, {
      board_payload: payload,
      expected_updated_at: expectedUpdatedAt ?? null,
    }, token),

  // Narration
  saveNarration: (figureId: number, narration: string, audioAsset?: string | null, token?: string): Promise<TutorialFigure> =>
    apiPut(`/figures/${figureId}/narration`, {
      narration,
      audio_asset: audioAsset ?? null,
    }, token),
  generateFigureAudio: (figureId: number, narration: string, token?: string): Promise<TutorialFigure> =>
    apiPost(`/figures/${figureId}/generate-audio`, { narration }, token),

  // Verify
  verifyFigure: (figureId: number, token?: string): Promise<TutorialFigure> =>
    apiPut(`/figures/${figureId}/verify`, {}, token),

  // Assets
  assetUrl: (relativePath: string): string => resolveApiUrl(`${READ_BASE}/assets/${relativePath}`),
};

// Read-only view of the tutorial API.
// The kiosk tutorial module is a READ-ONLY mirror — it must consume ONLY this
// export, never the write methods (saveBoardPayload / saveNarration /
// generateFigureAudio / verifyFigure), which remain galaxy-admin only.
// Enforced by src/api/__tests__/tutorialReadonly.guard.test.ts.
export const TutorialReadAPI = {
  getOgsVideoManifest: async (signal?: AbortSignal) => {
    const response = await apiFetch(OGS_VIDEO_MANIFEST_URL, { signal, credentials: 'omit', referrerPolicy: 'no-referrer' });
    if (!response.ok) throw new Error(`OGS video manifest ${response.status}`);
    return parseOgsVideoManifest(await response.json());
  },
  getOgsCourse: TutorialAPI.getOgsCourse,
  getOgsStep: (page: number, lang = 'zh-cn', boardVariant?: 'kiosk19'): Promise<OgsStep> =>
    apiGet(`/ogs-course/steps/${page}?lang=${encodeURIComponent(lang)}${boardVariant ? `&board_variant=${boardVariant}` : ''}`),
  getCategories: TutorialAPI.getCategories,
  getBooks: TutorialAPI.getBooks,
  getBook: TutorialAPI.getBook,
  getSections: TutorialAPI.getSections,
  getSection: TutorialAPI.getSection,
  getFigure: TutorialAPI.getFigure,
  assetUrl: TutorialAPI.assetUrl,
};
