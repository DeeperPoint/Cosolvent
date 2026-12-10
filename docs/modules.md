# Modules

Each module in `app/modules/` follows a consistent layered pattern: **router** (HTTP) → **service** (logic) → **repository** (database). Schemas define request/response models.

## Auth (`app/modules/auth/`)

Handles user registration, login, sessions, and admin bootstrap.

**Key behavior:**
- Sessions stored in Redis with configurable TTL
- HTTP-only cookies prevent XSS token theft
- Bootstrap endpoint creates the first admin (fails if one exists)
- Passwords hashed with bcrypt

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`

---

## Profiles (`app/modules/profiles/`)

Manages the full profile lifecycle: registration → draft → submit → approval → active profile.

**Key behavior:**
- Profiles double as marketplace listings (no separate listing entity)
- Draft system lets users save progress before submitting
- Schema engine validates fields against the marketplace config
- Completeness computed from required fields
- AI can generate profile content from uploaded documents
- Visibility engine filters fields based on viewer tier

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `ai_generation.py`, `ai_extraction.py`

---

## Files (`app/modules/files/`)

File upload, download, and management with S3 storage.

**Key behavior:**
- Files stored in AWS S3, metadata in MongoDB
- Three privacy levels: `public`, `protected`, `private`
- Files can be associated with a profile
- Owner-only deletion

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `storage.py`

---

## Communication (`app/modules/communication/`)

Conversations, messages, and real-time WebSocket messaging.

**Key behavior:**
- Conversation initiation follows permission engine rules
- Request/approval flow when `requires_approval: true`
- WebSocket connection per conversation for real-time updates
- Message edit and delete with WebSocket broadcast
- One conversation per pair: starting a conversation with someone you already have an open, pending or declined one with returns that one unchanged (a declined request can't be re-sent); a closed one is reopened as a fresh request carrying the new message
- The initial message is kept on a pending request too, as the introduction the receiver reads before accepting
- Conversations list and detail carry, per participant, `type_label`, `profile_id`, `ref` (short non-identifying handle), `is_synthetic`, `public_fields` (from `communication.summary_fields`) and, when the type has a media avatar, `avatar_file_id` (null unless this viewer may open it)
- Private asset sharing within conversations: every shared id must be a file the sender uploaded, all checked before anything is posted; each file message is broadcast
- Closing a conversation broadcasts `{"type": "conversation_closed"}`
- When an application is submitted for manual review, every admin gets an `application_submitted` notification (best-effort; never blocks the submission)
- Content types: text, image, video, audio, file

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `websocket.py`

**WebSocket protocol:**
1. Connect to `ws:///api/ws/{conversation_id}`
2. Send auth message: `{"type": "auth", "token": "session_token"}`
3. Send messages: `{"type": "message", "content": "..."}`
4. Server broadcasts to all connected participants

---

## Discovery (`app/modules/discovery/`)

Search and discovery combining keyword matching with vector similarity.

**Key behavior:**
- Searches respect `searchable_types` and `visible_in_search` config
- Filter fields defined in marketplace config
- Vector search via Pinecone (when enabled)
- Results filtered by viewer visibility tier
- Profiles indexed in background worker
- With a `discovery.matching` profile, every suggested match carries a `story`: a plain-words
  "why this match" (`headline`, `points`, the approved `route` if one unlocked it, and the
  `blocked` rules in words). Built from the score breakdown and fields both sides may see,
  no LLM call; all wording comes from field labels, slot names and participant type names
  (`match_story.py`)
- `GET /api/profiles/{type}/{id}/match-report/{candidate_id}` shows one pair from both
  sides: `forward` (how you score them) and `inverse` (how their own matching scores you).
  The inverse never shows the other side's own requirement values
- A pair a matching rule blocks from **either** side (blocker screen or a hard gate with no
  approved route) can't start a deal, whoever asks; the refusal doesn't say which rule
  (`matching.pair_block_reason`). The demo deal opener skips such pairs

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `vector_service.py`, `indexer.py`, `matching.py`, `match_story.py`, `coverage.py`

---

## Deals (`app/modules/deals/`)

Deal assembly: a chain of immutable story versions the parties acknowledge, stage by stage,
up to a non-binding Deal Brief.

**Key behavior:**
- Parties are anonymous at the first stage and named past it (`profiles/labels.py`, set by
  `story_progression.party_label_fields`); stage words come from `story_progression.stage_labels`
- Optional opening review (`story_progression.opening_review_by`): the opening story waits for
  the party it is about, who may strike lines (`POST /api/deals/{id}/opening/approve`)
- A pair a matching rule blocks from either side can't start a deal; an approved route the
  pair depends on is recorded on the deal (`route`) and stated in the brief with its to-dos
- Every brief of a deal with a synthetic party is stamped SYNTHETIC when read
- A settled matter can be reopened after handoff (the deal goes back to active); closed and
  cancelled deals can't
- Notifications: `deal_created`, `deal_opening_review`, `deal_reopened`, `deal_handoff`,
  `deal_cancelled`, plus the version and milestone events
- The deal view adds `stage_label`, `synthetic`, and `party_labels` once identities are revealed

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `composer.py`, `story.py`

---

## Notifications (`app/modules/notifications/`)

User notification system.

**Key behavior:**
- Notifications created by background workers on events
- Events: conversation request, message received, profile approved/rejected
- Read/unread tracking
- Every new notification is pushed to the user's open tabs (see Live updates below)

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`

---

## Live updates (`app/core/live.py`)

One WebSocket per browser tab tells the page when something it shows has changed, so it can
refetch without a reload. Only signals travel on the socket, never data: the page reloads
through the normal REST endpoints, which apply every permission check.

**Signals:**

| Signal | Sent to | When |
|---|---|---|
| `{"type": "deal_changed", "deal_id": "..."}` | every party of the deal | a successful `POST/PUT/PATCH/DELETE` under `/api/deals/{id}/...` |
| `{"type": "conversation_changed", "conversation_id": "..."}` | both participants | a successful write under `/api/conversations/{id}/...`, or a message sent over the conversation WebSocket |
| `{"type": "notification", "notification_type": "...", "data": {...}}` | the notification's user | every new notification, including those created by the worker |

Signals travel over Redis pub/sub (channel `cosolvent:live`), so the worker's notifications
reach open tabs too. Without Redis the API still delivers its own signals in-process. Pushing
is best effort and never fails the request behind it. Signals are sent after the response.

**Protocol:**
1. Connect to `ws:///api/live`
2. Within 10 seconds send `{"type": "auth", "token": "session_token"}` (the token may be left
   out when the `session_token` cookie is sent)
3. Server replies `{"type": "connected"}`; `{"type": "ping"}` gets `{"type": "pong"}`
4. Close code `4001`: missing or invalid session; `4400`: malformed first message

A client should also refetch when the tab regains focus, to cover signals missed while
disconnected.

---

## AI (`app/modules/ai/`)

RAG query pipeline, document knowledge base, and LLM configuration.

**Key behavior:**
- RAG: retrieve relevant document chunks → inject as context → generate LLM answer
- Threaded conversations with history
- Follow-up question generation
- Document ingestion with chunking and embedding
- Configurable LLM provider, model, temperature, max_tokens
- Editable prompt templates stored in MongoDB

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`, `llm_client.py`, `prompt_manager.py`, `document_processor.py`

---

## Admin (`app/modules/admin/`)

Complete operations console for marketplace management.

**Key behavior:**
- All endpoints require `admin` role
- Dashboard with aggregate stats
- User management: list, view, role change, deactivate/activate
- Application approval/rejection workflow
- Profile override: view any profile fully, change status
- Conversation oversight: browse and read any conversation
- AI/LLM management: models, settings, prompts, documents
- FAQ CRUD with sort ordering and active/inactive status
- Admin AI endpoints mirror `/api/ai/*` under `/api/admin/ai/*` for a unified admin namespace
- Rule coverage (`discovery/coverage.py`), computed with the matching engine's own checks:
  - `GET /api/admin/gate-coverage`: per hard gate, how many candidates it blocks (by the
    gated field's value), how many each route unlocks, and how many stay blocked. A rule a
    searcher sets for itself counts only for the searchers who set it
  - `POST /api/admin/escape-hatches/preview`: the same, plus what a draft route would newly
    unlock, before it is saved
  - `POST /api/admin/escape-hatches/{id}/evidence`: confirm or refute a route's evidence
    (and record its citation); only a cited, confirmed route unlocks a gate
  - `GET /api/admin/analytics/reach`: how many counterparties actually rank each profile,
    in bands. Runs one match per active searcher, so it is slow on a large market

**Files:** `router.py`, `service.py`, `schemas.py`, `repository.py`
