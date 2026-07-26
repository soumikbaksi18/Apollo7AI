# PRD: Critic Agent (Persona-Based Video Critique)

**Status:** Draft v1
**Owner:** Paramarsh Labs
**Fits into:** Production Genome — Workflow Canvas, as a new `Critic` stage sitting between `Director/Correction` and `Assembly/Export`

---

## 1. Overview

The Critic Agent lets a user define an arbitrary number of **personas** (free-text descriptions of a viewer archetype, e.g. "24yo TikTok editor, hates slow intros", "Cannes jury member, cares about color theory"). For a given video, the agent produces one written critique per persona, plus a quantitative "predicted engagement" signal derived from a neuro-prediction model. It slots into the Production Genome pipeline as a `Critic` stage: input is a rendered/assembled cut, output is a per-persona critique feed that can gate `Correction` (re-cut) before `Export`.

Two model backends do the work:

1. **TRIBE v2 (Brain API)** — a hosted, async inference API that predicts brain-activity-style signals per video segment. Used as a *quantitative* proxy for which segments are more/less "engaging" before any persona-specific language is generated.
2. **`nvidia/nemotron-nano-12b-v2-vl:free`** via OpenRouter — a vision-language model that receives sampled frames + the persona's instructions (+ optionally the TRIBE engagement curve) and writes the actual critique text.

This PRD covers the backend service, the integration contracts for both APIs, and a **standalone HTML test harness** (not wired into the main product UI) so the pipeline can be exercised end-to-end before any frontend work happens.

---

## 2. Where This Fits (Context)

From the workflow canvas sketch: `Story → Screenplay → Planning → [Visual / Audio / Casting / Locale] → Director → Assembly → Export`, with `Correction` hanging off `Director`. The **Critic** stage is annotated as sitting near `Director`/`Correction`, i.e. it reviews output *before* final `Assembly`/`Export`, and its output is expected to feed back into `Correction` (selective re-cut) rather than block `Export` directly.

From the persona sketch: the target UI (out of scope for this build) is a horizontal row of persona cards, each with an avatar + name and a `critic:` output box. The user adds personas via free text; each renders an independent critique for the same video.

**This PRD builds the backend + integration layer only.** No React/canvas node work is in scope — see Non-Goals.

---

## 3. Problem Statement

Directors/editors get one kind of feedback today: their own eye, or a generic single-voice AI critique. There's no cheap way to simulate "how would 5 different audience archetypes react to this cut" before spending real review cycles. Separately, there's no quantitative, model-derived signal (vs. purely linguistic opinion) about which segments of a cut are predicted to be more/less engaging.

---

## 4. Goals

- G1: User can define N personas as free text (name + description/instructions), stored and reusable across videos.
- G2: User can submit a video (upload or URL) and get back one critique per persona.
- G3: Critique generation is grounded in actual video content (sampled frames), not just a text prompt.
- G4: Optionally surface the TRIBE-derived per-segment engagement curve as structured data alongside the text critique, so personas can reference "the drop in engagement around 0:14".
- G5: Fully backend-testable via a single static HTML file, no dependency on the real product UI.
- G6: Design the backend contract so a future `Critic` canvas node can be dropped in without re-architecting.

## 5. Non-Goals

- NG1: No changes to the Production Genome canvas/React UI in this pass.
- NG2: No persona marketplace, sharing, or multi-tenant permissions.
- NG3: No fine-tuning or hosting of either model — both are consumed as external APIs as-is.
- NG4: No video editing / auto-correction. The Critic stage informs `Correction`, it doesn't perform it.
- NG5: No long-term video storage — TRIBE's own result files expire in ~6h, and this system should not become the archive.

---

## 6. User Stories

1. As a director, I add 4 personas ("Gen-Z scroller", "Documentary purist", "Studio exec", "My mom") and submit my rough cut, so I get 4 distinct critiques in one pass.
2. As a director, I see *why* a persona reacted negatively — tied to a timestamp/segment, not just vibes.
3. As a director, I re-run the same video against a 5th persona I just added, without re-running the first 4 (persona-level caching).
4. As an engineer, I can hit the backend directly (curl/HTML harness) without needing the canvas UI running.

---

## 7. System Architecture

```
                         ┌─────────────────────┐
                         │   Persona Store      │  (CRUD, in DB)
                         └─────────┬────────────┘
                                   │
 [Video upload/URL] ──▶ ┌─────────▼─────────────┐
                         │   Critic Orchestrator   │
                         │  (owns CriticJob state) │
                         └───┬─────────────┬──────┘
                              │                  │
                 ┌────────────▼───┐    ┌────────▼─────────┐
                 │  TRIBE Adapter  │    │  Frame Extractor  │
                 │ (async job/poll)│    │  (ffmpeg keyframes)│
                 └────────┬────────┘    └────────┬──────────┘
                           │  preds+segments        │  frames[]
                           └───────────┬────────────┘
                                       ▼
                          ┌────────────────────────┐
                          │  Segment/Frame Aligner   │
                          │ (engagement curve +     │
                          │  timestamped frames)    │
                          └────────────┬────────────┘
                                       ▼
                     for each persona ─┴─ fan-out
                                       ▼
                          ┌────────────────────────┐
                          │  VLM Critic Adapter      │
                          │  (OpenRouter / Nemotron) │
                          └────────────┬────────────┘
                                       ▼
                          ┌────────────────────────┐
                          │   Critic Result Store    │
                          └────────────────────────┘
                                       │
                                       ▼
                     GET /api/critic-jobs/{id}/results
```

Orchestration is a straightforward job-state-machine service (same shape as TRIBE's own `PENDING → STARTED → COMPLETED/FAILED`), so the whole thing can be a single lightweight backend (FastAPI recommended — matches TRIBE's own stack and keeps async/polling code idiomatic) with a job table and a worker (can literally be `asyncio` tasks for v1 scale, no need for a queue yet).

---

## 8. Data Model

```python
class Persona(BaseModel):
    id: str                    # uuid
    name: str                  # "Gen-Z scroller"
    system_prompt: str         # free text the user types — becomes the persona's instructions
    avatar_url: str | None     # optional, for future UI use
    created_at: datetime
    updated_at: datetime

class CriticJob(BaseModel):
    id: str                             # uuid
    video_source: Literal["upload","url"]
    video_ref: str                      # local path or URL
    persona_ids: list[str]
    tribe_job_id: str | None
    tribe_status: Literal["PENDING","STARTED","COMPLETED","FAILED"] | None
    status: Literal["PENDING","EXTRACTING_FRAMES","AWAITING_TRIBE","CRITIQUING","COMPLETED","FAILED"]
    error_message: str | None
    created_at: datetime
    updated_at: datetime

class Segment(BaseModel):
    index: int
    start_s: float
    end_s: float
    engagement_score: float     # normalized aggregate derived from TRIBE preds, see §9.4
    keyframe_path: str | None   # local path to extracted frame representing this segment

class CriticResult(BaseModel):
    job_id: str
    persona_id: str
    critique_text: str
    highlighted_segments: list[int]   # indices into Segment[] this critique explicitly calls out
    reasoning_details: dict | None    # raw OpenRouter reasoning_details, kept for debugging, not shown to end user
    created_at: datetime
```

---

## 9. External API Integration Details

### 9.1 TRIBE v2 (Brain API)

Base URL: `https://188pp6dxt4j5iu-8000.proxy.runpod.net`

| Step | Call | Notes |
|---|---|---|
| Submit (upload) | `POST /api/v1/jobs/analyze` (multipart, field `video`) | Use for user-uploaded files |
| Submit (URL) | `POST /api/v1/jobs/analyze-url` (json `{video_url}`) | Only if the video is already at a publicly downloadable URL — proxy user uploads through our own temp storage + signed URL if needed |
| Poll | `GET /api/v1/jobs/{job_id}/status` | Poll every 5s; states `PENDING → STARTED → COMPLETED`, or `FAILED` |
| Fetch | `GET /api/v1/jobs/{job_id}/result` → `.npz` | Only after `COMPLETED`. Contains `preds` (brain-activity predictions) and `segments` |

**Critical operational notes:**
- The endpoint has **no API-key auth today** — anyone with the URL can submit GPU jobs. This service must **never** be called from the browser directly; all calls go through our backend, which we can rate-limit and later swap for an authenticated TRIBE deployment without touching the frontend contract.
- Result files are cleaned up **~6 hours** after completion — the orchestrator must download and persist (or process into `Segment[]`) immediately on `COMPLETED`, never defer.
- Exact semantics of `preds`'s dimensionality aren't documented beyond "predicted brain-activity values" — treat it as opaque and compute a scalar `engagement_score` per segment defensively (§9.4), don't assume a specific shape beyond `(num_segments, ...)`.

### 9.2 Nemotron VL via OpenRouter

Model: `nvidia/nemotron-nano-12b-v2-vl:free`

- Standard OpenRouter chat-completions endpoint (`POST https://openrouter.ai/api/v1/chat/completions`), `Authorization: Bearer <OPENROUTER_API_KEY>` — **key lives server-side only**, never in the HTML test harness.
- Vision input: send sampled keyframes as image content blocks alongside the persona's `system_prompt` and a critique-instruction wrapper (see §11).
- `reasoning: {"enabled": true}` — the adapter should preserve `reasoning_details` verbatim across turns if we ever do a follow-up ("are you sure? look again at 0:14") turn per persona, per OpenRouter's documented pattern of passing `reasoning_details` back unmodified in the assistant turn.
- **It's a `:free` model** — expect aggressive rate limiting / occasional 429s. The adapter needs retry-with-backoff and a circuit breaker so one throttled persona doesn't fail the whole job; partial results should still return (§12).

### 9.3 Frame Extraction

- Use `ffmpeg` to extract keyframes. Two alignment strategies, pick one for v1:
  - **Fixed interval** (simplest, ships first): one frame every N seconds (configurable, default 3s), independent of TRIBE.
  - **TRIBE-aligned** (v1.1): once `segments` is known from TRIBE's result, extract one representative frame per segment (midpoint timestamp) so the engagement score and the frame shown to the VLM are for the *same* window.
- Cap total frames sent to the VLM per persona call (e.g. max 8–12) to control token/image cost — for longer videos, sample evenly or bias toward segments with extreme (very high/very low) engagement scores.

### 9.4 Deriving `engagement_score` from TRIBE `preds`

Since `preds`'s internal structure isn't guaranteed, the aligner should:
1. Load `preds` and `segments` from the `.npz`.
2. If `preds.shape[0] == segments.shape[0]` (one row per segment), reduce each row to a scalar via L2 norm (or mean of absolute value — pick one, log the choice) → `raw_score`.
3. Min-max normalize `raw_score` across the video to `[0,1]` → `engagement_score`.
4. If shapes don't line up as expected, log a warning, skip the quantitative signal for that job, and proceed with VLM-only critique (never hard-fail the whole job because of this — see §12).

This score is explicitly a **proxy**, and should be labeled as such anywhere it's surfaced ("predicted engagement (model proxy)"), not asserted as ground truth audience reaction.

---

## 10. Backend API (service we build)

```
POST   /api/personas                     create persona {name, system_prompt, avatar_url?}
GET    /api/personas                     list personas
GET    /api/personas/{id}                get one
PUT    /api/personas/{id}                update
DELETE /api/personas/{id}                delete

POST   /api/critic-jobs                  {video: file} multipart  OR  {video_url: str} json
                                          {persona_ids: [str, ...]}
                                          → {job_id, status: "PENDING"}

GET    /api/critic-jobs/{id}/status      → {job_id, status, tribe_status, error_message, updated_at}

GET    /api/critic-jobs/{id}/results     → {
                                              job_id, status,
                                              segments: Segment[],           # engagement curve, may be empty
                                              results: CriticResult[]        # one per persona, may arrive partially
                                            }
```

`status` values: `PENDING → EXTRACTING_FRAMES → AWAITING_TRIBE → CRITIQUING → COMPLETED`, with `FAILED` reachable from any state. `AWAITING_TRIBE` and frame extraction can run concurrently — don't serialize them.

The results endpoint is designed to be **pollable and partial**: as each persona's critique finishes, it should appear in `results[]` even before the whole job is `COMPLETED`, so a future UI can stream persona cards in as they land (matches the "4 independent critic boxes" sketch — no reason to block all 4 on the slowest one).

---

## 11. Persona Prompt Template

```
SYSTEM:
You are acting as the following viewer persona. Stay fully in character.
Persona: {persona.name}
Persona instructions: {persona.system_prompt}

You are shown {N} frames sampled from a video, in chronological order,
each labeled with its approximate timestamp.
{if engagement_curve provided:}
You are also given a predicted-engagement curve for this video (0=low, 1=high),
per segment. Treat it as a hint about pacing, not a verdict.
Curve: {compact segment→score list}

Write a critique of this video from your persona's point of view.
Be specific: reference timestamps/segments where relevant.
Keep it under 200 words. Do not break character. Do not narrate that you
are an AI or that you were given a curve — just critique the video.

USER: [frame_1 image, "t=0:00"] [frame_2 image, "t=0:03"] ... Critique this cut.
```

The "don't break character / don't narrate the mechanism" instruction matters — the whole point is a persona-flavored critique, not a meta-commentary on the pipeline.

---

## 12. Error Handling & Edge Cases

| Case | Handling |
|---|---|
| TRIBE job `FAILED` | Log, proceed VLM-only (no engagement curve), mark job `status` with a soft warning, don't fail the whole `CriticJob`. |
| TRIBE unreachable / timeout (no state change after e.g. 10 min) | Mark `tribe_status: TIMEOUT`, proceed VLM-only. |
| `preds`/`segments` shape mismatch | Skip quantitative signal (§9.4), continue. |
| OpenRouter 429 for one persona | Retry w/ backoff (3 attempts); if still failing, mark that `CriticResult` as `status: "FAILED"` with an error string, **do not fail other personas' results**. |
| Video too short for multiple segments | Fall back to single-segment / whole-video critique, skip engagement curve. |
| User submits 0 personas | Reject at `POST /api/critic-jobs` with 400 — a critic job needs at least one persona. |
| Duplicate submission of same video+persona set | Not deduped in v1 — acceptable to re-run; note as a future optimization (cache by video hash + persona id). |

---

## 13. Security & Operational Notes

- **TRIBE has no auth.** Treat its URL like a shared secret even though it isn't cryptographically one — never embed it in any client-side code (including the test harness). All TRIBE calls originate from the backend only.
- **OpenRouter key** stays in backend env config, never shipped to any HTML/JS the browser can read.
- Rate-limit our own `POST /api/critic-jobs` endpoint (e.g. per-IP or per-user) specifically *because* we're fronting an unauthenticated GPU endpoint — a leak of our own API would transitively be a leak of free GPU compute.
- Uploaded videos: store in a scratch dir with a TTL cleanup job (align roughly with TRIBE's own 6h window — no reason to keep source video longer than the derived artifacts need).

---

## 14. Testing Plan — Standalone HTML Harness

Per explicit requirement: **no integration into the real Production Genome UI**. Deliverable is a single self-contained `sample_ui.html` (vanilla JS, no build step) that:

- Lets you set the backend base URL (defaults to `http://localhost:8000`).
- Lets you add/remove personas (name + instructions), mirroring the sketch's "critic:" boxes.
- Lets you upload a video file or paste a URL.
- Submits a `CriticJob`, polls `/status`, then polls `/results` and renders each persona's critique into its own card as it arrives (partial results supported).
- Shows the engagement curve as a simple inline bar/sparkline if segments are present.
- Has zero dependency on the real frontend, the canvas, or any auth — it's a debug tool, and the file makes that explicit in a header comment.

See `sample_ui.html` (companion file).

---

## 15. Success Criteria (v1)

- SC1: Given a ~30s test video and 3 personas, all 3 critiques return within ~90s end-to-end (bounded mostly by TRIBE + free-tier VLM latency).
- SC2: A TRIBE failure does not prevent critiques from being generated.
- SC3: An OpenRouter failure for one persona does not block the other personas' results.
- SC4: The HTML harness can run the full flow with zero code changes to the backend contract, so it's still valid once the real `Critic` canvas node is built.

---

## 16. Rollout Plan

- **Phase 1 (this PRD):** Backend service (personas CRUD, critic-jobs orchestration, TRIBE + OpenRouter adapters, frame extraction) + `sample_ui.html` harness.
- **Phase 2:** Wire a `Critic` node into the Production Genome canvas (per the sketch's red arrow, between `Director/Correction` and `Assembly`), using the same backend API — no backend changes expected.
- **Phase 3:** Persona reuse/library across projects, engagement-curve-aware auto-suggestions to `Correction`.

---

## 17. Open Questions

- Do we need TRIBE-aligned frame sampling (§9.3, v1.1) in the first pass, or is fixed-interval sampling good enough to ship? (Recommend: ship fixed-interval first, it decouples the VLM path from TRIBE entirely.)
- Should personas support an optional reference image/avatar upload now, or is text-only sufficient for v1? (Sketch shows avatars, but they read as placeholder stock photos, not user-configurable — recommend deferring.)
- Any budget/plan constraints on OpenRouter beyond the `:free` tier we should design a paid-fallback path for?
- Do we want the "don't break character" critique to be strictly persona-only, or should there also be an optional aggregate/meta-summary across all personas (e.g. "3/4 personas flagged the intro as slow")?

---

## 18. Effort Estimate (rough, single engineer)

| Piece | Estimate |
|---|---|
| Persona CRUD + job orchestrator skeleton (FastAPI) | 0.5 day |
| TRIBE adapter (submit/poll/download/parse) | 0.5 day |
| Frame extraction (ffmpeg, fixed-interval) | 0.5 day |
| VLM critic adapter (OpenRouter, retries, prompt template) | 1 day |
| Aligner + engagement_score derivation | 0.5 day |
| API wiring + partial-results polling | 0.5 day |
| `sample_ui.html` harness | 0.5 day |
| **Total** | **~4 days** |