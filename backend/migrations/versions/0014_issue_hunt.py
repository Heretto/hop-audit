"""issue hunts: run mode and hunt state

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-11 10:00:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('audit_runs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('mode', sa.String(length=8), server_default='full', nullable=False))
        batch_op.add_column(sa.Column('hunt', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('audit_runs', schema=None) as batch_op:
        batch_op.drop_column('hunt')
        batch_op.drop_column('mode')
