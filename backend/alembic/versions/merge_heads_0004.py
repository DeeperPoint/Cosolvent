"""Merge the two heads left by standing-interest matching and the marketplace snapshot.

`alembic upgrade head` requires a single head, and the graph had two, both
branching from `mkt_ce1dfeba9e4d`:
  * standing_interests_0001             (standing interests and interest matches)
  * mkt_637f9540aa68                    (generated marketplace snapshot)

The two branches touch disjoint tables (`interest_matches` and its companions
on one side, `marketplace_roles` and `marketplace_role_permissions` on the
other), so joining them needs no schema change. This is a no-op merge
revision, the same pattern as `merge_heads_0003`.

Revision ID: merge_heads_0004
Revises: standing_interests_0001, mkt_637f9540aa68
Create Date: 2027-01-01
"""

from __future__ import annotations

# revision identifiers, used by Alembic.
revision = "merge_heads_0004"
down_revision = (
    "standing_interests_0001",
    "mkt_637f9540aa68",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
