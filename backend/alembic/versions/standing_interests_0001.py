"""Standing interests and durable matches: deferred matching across time.

Matching was computed inside a search request and discarded. Nothing persisted, so
the system could answer "who matches me now" and not "tell me when someone does" --
a supplier arriving in March could never reach a buyer who looked in January.

Two tables. `standing_interests` is the remembered need; `interest_matches` is what
has been found for it so far.

The unique constraint on (interest_id, candidate_profile_id) is the dedup guarantee.
It lives here rather than in the services because the arrival path and the periodic
sweep are *meant* to race on the same pair -- the sweep's whole job is catching what
arrival missed -- and only a database constraint makes the loser a silent no-op
instead of a duplicate notification.

Indexes are chosen for the two hot reads this feature adds:
  - the arrival path: "every active interest whose target_type is <this type>"
  - the sweep: "active interests, oldest cursor first"
and for the one read the API adds: "my matches, newest first".

Idempotent throughout (IF NOT EXISTS), because tests build their schema with
`metadata.create_all()` rather than by migrating, so both paths must converge.

Revision ID: standing_interests_0001
Revises: mkt_ce1dfeba9e4d
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op

# revision identifiers, used by Alembic.
revision = "standing_interests_0001"
down_revision = "mkt_ce1dfeba9e4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS standing_interests (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            profile_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            participant_type TEXT NOT NULL,
            target_type TEXT NOT NULL,
            criteria JSONB NOT NULL DEFAULT '{}'::jsonb,
            min_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'active',
            expires_at TIMESTAMPTZ,
            last_swept_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # The arrival path's lookup: an incoming profile of type T asks for every active
    # interest seeking T. Partial on status so the index holds only live rows.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_standing_interests_target_active "
        "ON standing_interests (target_type) WHERE status = 'active'"
    )
    # The sweep's batch selection: oldest cursor first, so a backlog drains in order
    # and no interest can starve behind a busier one.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_standing_interests_sweep "
        "ON standing_interests (last_swept_at NULLS FIRST) WHERE status = 'active'"
    )
    # "My interests", and the cascade's own lookup when a profile is deleted.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_standing_interests_profile "
        "ON standing_interests (profile_id)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS interest_matches (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            interest_id UUID NOT NULL REFERENCES standing_interests(id) ON DELETE CASCADE,
            profile_id UUID NOT NULL,
            candidate_profile_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            score DOUBLE PRECISION NOT NULL,
            score_breakdown JSONB NOT NULL DEFAULT '{}'::jsonb,
            state TEXT NOT NULL DEFAULT 'new',
            scorer_version TEXT NOT NULL DEFAULT '1',
            matched_by TEXT NOT NULL DEFAULT 'arrival',
            matched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_interest_matches_interest_candidate
                UNIQUE (interest_id, candidate_profile_id)
        )
        """
    )
    # "My matches, newest first" -- the only read the API adds.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_interest_matches_profile_recent "
        "ON interest_matches (profile_id, matched_at DESC)"
    )
    # The invalidation path: when a candidate's profile changes materially, find every
    # match that rests on it. Without this, marking matches stale is a sequential scan.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_interest_matches_candidate "
        "ON interest_matches (candidate_profile_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS interest_matches")
    op.execute("DROP TABLE IF EXISTS standing_interests")
