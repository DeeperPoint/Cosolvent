# Marketplace Configuration

The `marketplace.yaml` file is the single source of truth for all runtime behavior. It defines the marketplace identity, participant types, profile schemas, onboarding workflows, communication rules, and discovery settings.

## Configuration Structure

```yaml
marketplace:
  name: "GrainPlaza"
  description: "Connecting specialty grain producers with global buyers"
  industry: "Specialty Agriculture"

participant_types:
  - name: Producer
    slug: producer
    role: supply           # supply | demand | facilitator
    permissions:
      can_list: true
      can_search: false
      can_initiate_conversation: false
      can_receive_conversation: true
      can_share_private_assets: true
      requires_onboarding: true
      requires_approval: true
      visible_in_search: true

  - name: Buyer
    slug: buyer
    role: demand
    permissions:
      can_list: false
      can_search: true
      can_initiate_conversation: true
      can_receive_conversation: true
      can_share_private_assets: false
      requires_onboarding: true
      requires_approval: false
      visible_in_search: false

profile_schemas:
  producer:
    sections:
      - name: Basic Information
        fields:
          - name: farm_name
            label: Farm Name
            type: text           # text|number|select|multi_select|date|file|rich_text|location
            required: true
            visibility: public   # public|protected|private
            searchable: true
          - name: country
            label: Country
            type: select
            required: true
            options: [Canada, USA, Brazil]
            visibility: public
            searchable: true
  buyer:
    sections:
      - name: Organization
        fields:
          - name: org_name
            label: Organization Name
            type: text
            required: true
            visibility: public
            searchable: true

onboarding:
  producer:
    requires_approval: true
    approval_type: manual          # manual | auto
    document_upload_required: true
    ai_extraction_enabled: true
    ai_profile_generation: true
    welcome_email_on_approval: true
    profile_completeness_threshold: 80
  buyer:
    requires_approval: false
    approval_type: auto
    document_upload_required: false
    ai_extraction_enabled: false
    ai_profile_generation: false
    welcome_email_on_approval: true
    profile_completeness_threshold: 100

communication:
  conversation_rules:
    - initiator: buyer
      receiver: producer
      requires_approval: true

discovery:
  searchable_types: [producer]
  filter_fields: [country, primary_crops]
  result_visibility:
    anonymous: public
    authenticated: protected
  access:
    anonymous_search_enabled: false
    anonymous_filter_mode: public_only   # public_only | none | all
  ai:
    vector_search_enabled: true
    rag_query_enabled: true
    follow_up_suggestions: true
    profile_retrieval_mode: rag_strict   # hybrid | rag_strict
    rag_failure_behavior: service_unavailable  # service_unavailable | empty
    profile_similarity_threshold: 0.25
    max_vector_candidates: 500
```

## Sections

### `marketplace`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Marketplace display name |
| `description` | string | No | Short description |
| `industry` | string | No | Industry vertical |

### `participant_types`

2–3 participant types are required. Each type has:

| Field | Type | Description |
|-------|------|-------------|
| `name` | string | Display name |
| `slug` | string | URL-safe identifier |
| `role` | `supply` / `demand` / `facilitator` | Market role |
| `permissions` | object | Permission flags (see below) |

#### Permissions

| Permission | Description |
|------------|-------------|
| `can_list` | Can this type be listed/browsed |
| `can_search` | Can this type search for others |
| `can_initiate_conversation` | Can start conversations |
| `can_receive_conversation` | Can receive conversation requests |
| `can_share_private_assets` | Can share private files in conversations |
| `requires_onboarding` | Must complete onboarding flow |
| `requires_approval` | Needs admin approval to activate |
| `visible_in_search` | Appears in search results |

### `profile_schemas`

One schema per participant type slug. Each schema has sections, each section has fields.

#### Field Types

| Type | Python Type | Notes |
|------|-------------|-------|
| `text` | `str` | Free-text input |
| `number` | `float` | Numeric input |
| `select` | `str` | Single-choice; `options` required |
| `multi_select` | `list[str]` | Multi-choice; `options` required |
| `date` | `str` | Date string |
| `file` | `str` | File reference ID |
| `rich_text` | `str` | Formatted text |
| `location` | `dict` | Location object |

#### Field Properties

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `name` | string | — | Unique field identifier |
| `label` | string | — | Display label |
| `type` | string | — | One of the types above |
| `required` | bool | `false` | Required for profile completeness |
| `options` | list | — | Choices for select/multi_select |
| `visibility` | string | `public` | `public`, `protected`, or `private` |
| `searchable` | bool | `false` | Included in search index |

#### Visibility Levels

| Level | Who can see | Use case |
|-------|-------------|----------|
| `public` | Everyone (including anonymous) | Farm name, company name |
| `protected` | Authenticated users only | Production capacity, pricing |
| `private` | Profile owner + admins only | Financial notes, internal data |

### `onboarding`

One config per participant type slug.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `requires_approval` | bool | `true` | Admin must approve profile |
| `approval_type` | `manual` / `auto` | `manual` | Approval mechanism |
| `document_upload_required` | bool | `false` | Must upload documents during onboarding |
| `ai_extraction_enabled` | bool | `false` | AI extracts fields from documents |
| `ai_profile_generation` | bool | `false` | AI generates profile content |
| `welcome_email_on_approval` | bool | `true` | Send email when approved |
| `profile_completeness_threshold` | int | `100` | Minimum completeness % to submit |

### `communication`

| Field | Type | Description |
|-------|------|-------------|
| `conversation_rules` | list | Who can message whom |
| `summary_fields` | map type → list[string] | Optional. Per participant type, the profile fields shown next to each person in the inbox and chat header, so two people of the same type can be told apart. Each must be a field of that type and not `private` (checked at load); values still pass the discovery visibility filter. Also used for the one-line summary in the admin "application submitted" alert |

```yaml
communication:
  summary_fields:
    producer: [primary_crops, country]
```

Each rule:

| Field | Type | Description |
|-------|------|-------------|
| `initiator` | string | Type slug that starts the conversation |
| `receiver` | string | Type slug that receives the request |
| `requires_approval` | bool | Whether the receiver must accept first |

### `discovery`

| Field | Type | Description |
|-------|------|-------------|
| `searchable_types` | list[string] | Type slugs that appear in search |
| `filter_fields` | list[string] | Field names available as search filters |
| `result_visibility.anonymous` | `public` | Fields shown to anonymous users |
| `result_visibility.authenticated` | `public` / `protected` | Fields shown to logged-in users |
| `access.anonymous_search_enabled` | bool | Allow unauthenticated use of `/api/search` |
| `access.anonymous_filter_mode` | `public_only` / `none` / `all` | Anonymous filter policy |
| `ai.vector_search_enabled` | bool | Enable semantic/vector search |
| `ai.rag_query_enabled` | bool | Enable RAG Q&A |
| `ai.follow_up_suggestions` | bool | Enable AI follow-up suggestions |
| `ai.profile_retrieval_mode` | `hybrid` / `rag_strict` | Profile search retrieval strategy |
| `ai.rag_failure_behavior` | `service_unavailable` / `empty` | Strict-mode behavior when vector retrieval is unavailable |
| `ai.profile_similarity_threshold` | float (0..1) | Minimum vector similarity score in strict mode |
| `ai.max_vector_candidates` | int (`>= 1`) | Max vector candidates used during ranking |

#### `discovery.matching` — suggested-match scoring & gates (optional)

Controls how `/api/roles/{type}/{id}/matches` scores and filters counterpart
profiles. **Omit it and the engine uses its legacy blend** (semantic similarity +
mean field overlap), so existing configs are unaffected. When present, the
composite is `vector_weight · vector + Σ slot.weight · slot_score`, and any
candidate that fails a **hard gate** is excluded from `results` and returned
(flagged, with reasons) in a separate `gated` list.

```yaml
discovery:
  matching:
    default:                     # weight table used for any target type…
      vector_weight: 0.6         # semantic-similarity contribution
      slots:                     # weighted soft dimensions
        - name: geography
          fields: [country]
          comparator: scalar_eq  # see the comparator table below
          weight: 0.4
      hard_gates:                # mandatory conditions; failing one excludes the match
        - name: accreditation
          field: iso_17025_accredited
          op: equals             # equals | in | gte | lte | present | covers
          value: true
        - name: required_certifications   # a rule each searcher sets for itself
          field: certifications           # read from the candidate
          op: covers
          value_field: required_certifications  # read from the SEARCHER's profile
          label: "the buyer's rule that suppliers hold every certification it lists"  # for deal briefs
    per_target:                  # …optionally overridden per counterpart type
      facilitator:
        vector_weight: 1.0
```

`vector_weight` plus all `slot.weight`s **must sum to 1.0**. Slot/gate `fields`
must exist in a profile schema. Each match result carries a `score_breakdown`
(the vector score, each slot's score/weight, and per-gate pass/fail with a reason)
so the "why matched / why gated out" is fully explained by the engine — no
scoring logic lives in the frontend.

**Slot comparators** (how a slot's fields become a 0–1 score):

| Comparator | Score |
|---|---|
| `scalar_eq` | 1 if equal, else 0 (per field, averaged) |
| `jaccard` | set overlap of the two values (lists, or scalars as one-item sets) |
| `numeric_proximity` | 1 − normalised absolute difference |
| `window_overlap` | date-range overlap ÷ the union of both ranges. Field value: `[start, end]` or `{start, end}` |
| `window_coverage` | date-range overlap ÷ the **shorter** range: 1 when one window sits inside the other, so the side with the wider window (always available, always buying) is never marked down for being flexible |
| `answer_agreement` | for answers stored as `"<question>:<option>"` tags: the share of questions both sides answered where they chose the same option. A question only one side answered doesn't count; with none in common the field is skipped |

**Hard gate ops:** `equals`, `in`, `gte`, `lte` compare the candidate's value with the
required one; `present` needs the field filled in; `covers` needs the candidate's list
to hold every item of the required list (the reason names what is missing).

**Fixed rule or the searcher's own rule.** `value` fixes a gate for every searcher.
`value_field` instead reads the required value from that field of the *searching*
profile, so each searcher sets its own rule (a buyer's required certifications, a
seller's minimum order). A searcher who leaves that field empty sets no rule, and the
gate passes. Set `value` or `value_field`, not both; `value_field` must exist in a
profile schema, and makes no sense with `present`.

**Routes (escape hatches) can read both sides.** A route's condition is one predicate
(`field`, `op`, `value`, like a gate) or `all: [...]` (every part must pass, never empty).
A part may read the searcher instead of the candidate (`side: searcher`) or compare with
the searcher's value of a field (`value_field`). A part that needs the searcher fails
closed when the searcher's field is empty, so the gate is enforced normally:

```json
{"all": [
  {"field": "accepts_equivalents", "op": "equals", "value": true, "side": "searcher"},
  {"field": "certifications", "op": "in", "value": ["equivalent_cert"]}
]}
```

### `story_progression` — deal stories and briefs (optional)

How a deal's story is told, stage by stage. Every option has a default, so the section
can be omitted.

```yaml
story_progression:
  disclosure_levels: [anonymous, named, deal_context]   # the stages; the first is anonymous
  stage_labels:                    # this market's words for each stage (default: the level name)
    named: identities revealed
    deal_context: terms assembled
  stage_agreed_text:               # recorded when every principal agrees to move on
    named: Both sides agreed to reveal who they are.   # default: "Both sides agreed to move on to <label>."
  opening_review_by: [producer]    # see below; empty = off
  party_label_fields:              # what a party is called once identities are revealed
    producer: primary_crops        # "Barley PR-012"; a type not listed: "Buyer BU-3F9A21"
```

- **Names by stage.** At the anonymous stage a party is "a <participant type name>". Past
  it, each party is named by the value of its `party_label_fields` field (the first item of
  a list) or its type name, plus a short reference from its record (`PR-012`). Nothing is
  invented.
- **Opening review.** When someone opens a deal with a party whose type is listed in
  `opening_review_by`, the opening story waits for that party: they read it line by line
  and strike anything they don't want on the record (`POST /api/deals/{id}/opening/approve`
  with `{"strike": [line indexes]}`). Only then is the first version composed and shown to
  the other side, who sees only that a review is pending.
- **Synthetic stamp.** A Deal Brief for a deal with any synthetic party starts with a
  "SYNTHETIC" notice, added when the brief is read, so no reader can get it unstamped.
- **Route.** When an approved route (escape hatch) let the pair through a hard gate, the
  deal records it and the brief says so: the route's rationale and authority, the rule it
  lifted (the gate's `label`), and the route's `requires` list as to-dos.

`stage_labels` and `stage_agreed_text` keys must be disclosure levels;
`opening_review_by` and `party_label_fields` must name participant types, and each label
field must exist in that type's profile schema.

## Cross-Validation Rules

The config is validated at load time. The following constraints are enforced:

1. **2–3 participant types** required (MVP limit)
2. **Profile schema** must exist for every participant type
3. **Onboarding config** must exist for every participant type
4. **Conversation rules** must reference valid type slugs
5. At least one type must have **`can_search: true`**
6. At least one type must have **`visible_in_search: true`**
7. **`searchable_types`** must reference valid type slugs
8. **`searchable_types`** must only include types with **`visible_in_search: true`**
9. **`filter_fields`** must exist in at least one profile schema
10. `select`/`multi_select` fields must have **`options`** defined
11. `ai.profile_similarity_threshold` must be within **0..1**
12. `ai.max_vector_candidates` must be **>= 1**
13. `discovery.matching` weights (`vector_weight` + slot weights) must **sum to 1.0**; slot names unique
14. `discovery.matching` slot/gate **fields must exist** in a profile schema; `per_target` keys must be valid type slugs

## CLI Validation

Validate a config file without starting the server:

```bash
python -m cli validate marketplace.yaml
```

On success, prints the marketplace name and participant types. On failure, prints per-field validation errors with their location.
