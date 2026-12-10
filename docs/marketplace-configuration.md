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
| `reachability` | can the two sides actually meet? 1 when every slot field (e.g. `region`) is the same on both sides; otherwise the best `reach.ways` score whose condition holds, else 0 (or 0 when a slot field is missing). Then every `reach.factors` entry whose condition holds multiplies the score. It asks "does anything prevent this", so a side willing to travel is never marked down because the other side didn't need it. The match shows how it scored in words (`score_breakdown.slots.<name>.reason`) |

**Reachability rules.** `ways` and `factors` use the route condition format (below): `field`,
`op`, `value`, `side: searcher`, `value_field`, or `all: [...]`. Every field they name must
exist in a profile schema.

```yaml
slots:
  - name: reach
    comparator: reachability
    fields: [region]
    weight: 0.2
    reach:
      ways:
        - {score: 0.8, label: "the producer delivers", when: {field: delivers, op: equals, value: "yes"}}
        - {score: 1.0, label: "the buyer collects", when: {side: searcher, field: collects, op: equals, value: "yes"}}
      factors:
        - {factor: 0.5, label: "cold chain needed", when: {side: searcher, field: needs_cold_chain, op: equals, value: "yes"}}
```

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

#### `discovery.plain_query` — plain-words search (optional)

Reads a search like "barley growers in Canada, 500+ tonnes" into exact conditions on
fields the searcher may see, then ranks what passes by meaning and by the words left over.
The response adds `understood` (how it read the words) and `leftover`.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | `false` | Turn it on |
| `fields` | list[string] | every visible select field | Limit which `select`/`multi_select` fields are read from their options |
| `synonyms` | map field → {phrase: value or [values]} | `{}` | Other words for option values: plurals, local names, abbreviations. Values must be options of that field; the field can't be `private` |
| `numbers` | list of `{field, units, label?}` | `[]` | Read "5+ years", "at least 500 tonnes", "under 10 t" into a minimum or maximum on a `number` field |
| `stopwords` | list[string] | `[]` | Words to ignore on top of the built-in list |

Every option of a visible select field names itself (its value, and the same with `_`
read as a space). A short option (three characters or fewer, like a region code `ON`)
counts only when typed exactly as stored, so "ON" is a place and "on" is just a word. A
field the searcher can't see (private, or protected for an anonymous visitor) is never
searched, even when a word names one of its values.

```yaml
discovery:
  plain_query:
    enabled: true
    synonyms:
      primary_crops: {barley growers: Barley, malting barley: Barley}
    numbers:
      - {field: annual_production, units: [tonnes, t], label: tonnes}
```

### `privacy` — hiding controls (optional)

Some participants can't be seen to be looking. A `hiding` rule lets participants of type
`who` hide by name from profiles of `from_types` (those see nothing of them: not in
matches, browse, search, the profile page or its media) and, when `browse` is true, hide
from browse and search entirely (matching can still propose them). An `interest` rule lets
a `sender` tell a `receiver` profile they're interested without writing first or being
named. Settings are stored outside profile fields, so they never reach matching or an AI
summary. Admins are never hidden from.

```yaml
privacy:
  hiding:
    - {who: producer, from_types: [buyer], browse: true}
  interest:
    - {sender: producer, receiver: buyer}
```

### `media` — profile photos and files (optional)

Per participant type, the kinds of photos and files its profiles carry. Each kind is
stored as an upload under its `name` (send it as the upload's `category`), never as a
profile field.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | string | — | Kind slug, unique across the market; not `onboarding`, `profile`, `general`, `evidence` or `document` |
| `label` | string | — | Display name |
| `kind` | `image` / `document` | `image` | Images: JPEG, PNG, WebP. Documents add PDF and Word. Checked by the file's first bytes; SVG is refused |
| `role` | `avatar` / `gallery` / `document` | `gallery` | One avatar per type (an image, `max: 1`, replaced on re-upload); avatars and galleries must be images |
| `max` | int | `1` | How many a profile may hold |
| `shown` | `any` / `after_opt_in` / `after_reveal` | `any` | Who may open it besides the owner and admins: anyone who may see the profile; the two have an accepted conversation or share a deal; or they share a deal past its first (anonymous) disclosure stage |

```yaml
media:
  producer:
    - {name: farm_photo, kind: image, role: avatar, shown: after_reveal}
    - {name: field_photo, kind: image, role: gallery, max: 12, shown: after_opt_in}
```

### `showcase` — curated questions and the guided walk (optional)

| Field | Description |
|-------|-------------|
| `questions` | Per participant type, the "Ask about this" questions precomputed for the showcase. A type with none uses the generic templates |
| `guided_walk.searcher_type`, `target_type` | The two sides of the fixed pair a guided demo walks through: among synthetic profiles, the highest-scoring pair that a confirmed route lets through a rule |
| `guided_walk.gate` | The rule the route must lift. Default: any rule set for every searcher (not a searcher's own requirement) |
| `guided_walk.slip` | "Time passes": `field` (a `date_range` on the target) moves by `days`, and the pair is re-scored; `slot` names the score shown before and after |

### `admin` (optional)

| Field | Default | Description |
|-------|---------|-------------|
| `allow_role_changes` | `true` | `false` refuses `PUT /api/admin/users/{id}/role`, so nobody is promoted from the console (bootstrap still creates the first admin) |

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
15. `reach` only on a `reachability` slot; every field its conditions name must exist
16. `discovery.plain_query`: synonym fields exist and aren't private, synonym values are options of their field; `numbers` name `number` fields
17. `privacy`, `media` and `showcase` name valid participant types; media kind names are unique; one avatar per type, an image with `max: 1`; a walk's `slip.field` is a `date_range` of the target type

## CLI Validation

Validate a config file without starting the server:

```bash
python -m cli validate marketplace.yaml
```

On success, prints the marketplace name and participant types. On failure, prints per-field validation errors with their location.
