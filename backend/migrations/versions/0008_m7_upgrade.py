"""M7 schema upgrade: BM25 columns & index, worker/routing columns, memory summaries & preferences."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.services.retrieval.tokenizer import tokenize_for_bm25

revision = "0008_m7_upgrade"
down_revision = "0007_observability"
branch_labels = None
depends_on = None


def upgrade():
    # 1. document_chunks BM25 & parent_content columns + backfill + BM25 index
    op.add_column(
        "document_chunks",
        sa.Column("bm25_title_heading", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "document_chunks",
        sa.Column("bm25_body", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "document_chunks",
        sa.Column("parent_content", sa.Text(), nullable=True),
    )

    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT dc.id, dc.content, dc.anchor, d.title "
            "FROM document_chunks dc "
            "JOIN document_versions dv ON dc.version_id = dv.id "
            "JOIN documents d ON dv.document_id = d.id"
        )
    ).fetchall()
    for row in rows:
        anchor = row.anchor if isinstance(row.anchor, dict) else {}
        heading = str(anchor.get("heading", ""))
        title_tokens = tokenize_for_bm25(f"{row.title} {heading}")
        body_tokens = tokenize_for_bm25(row.content or "")
        conn.execute(
            sa.text(
                "UPDATE document_chunks "
                "SET bm25_title_heading = :th, bm25_body = :bd "
                "WHERE id = :cid"
            ),
            {"th": title_tokens, "bd": body_tokens, "cid": row.id},
        )

    op.execute(
        "CREATE INDEX ix_document_chunks_bm25 ON document_chunks "
        "USING bm25 (id, version_id, (bm25_title_heading::pdb.whitespace), (bm25_body::pdb.whitespace))"
    )

    # 2. agent_runs worker/heartbeat/routing columns
    op.add_column("agent_runs", sa.Column("worker_id", sa.String(length=64), nullable=True))
    op.add_column(
        "agent_runs",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("agent_runs", sa.Column("route_intent", sa.String(length=32), nullable=True))
    op.create_index("ix_agent_runs_status_heartbeat", "agent_runs", ["status", "heartbeat_at"])

    # 3. conversation_summaries table
    op.create_table(
        "conversation_summaries",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("summary_text", sa.Text(), nullable=False),
        sa.Column(
            "covered_until_message_id",
            UUID(as_uuid=True),
            sa.ForeignKey("messages.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("profile_revision", sa.Integer(), nullable=False),
        sa.Column(
            "dependent_version_ids",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_conversation_summaries_conversation_id",
        "conversation_summaries",
        ["conversation_id"],
        unique=True,
    )

    # 4. user_preferences table
    op.create_table(
        "user_preferences",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("default_city", sa.String(length=64), nullable=True),
        sa.Column(
            "response_style",
            sa.String(length=16),
            nullable=False,
            server_default="balanced",
        ),
        sa.Column("extra", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade():
    op.drop_table("user_preferences")
    op.drop_index("ix_conversation_summaries_conversation_id", table_name="conversation_summaries")
    op.drop_table("conversation_summaries")
    op.drop_index("ix_agent_runs_status_heartbeat", table_name="agent_runs")
    op.drop_column("agent_runs", "route_intent")
    op.drop_column("agent_runs", "heartbeat_at")
    op.drop_column("agent_runs", "worker_id")
    op.execute("DROP INDEX IF EXISTS ix_document_chunks_bm25")
    op.drop_column("document_chunks", "parent_content")
    op.drop_column("document_chunks", "bm25_body")
    op.drop_column("document_chunks", "bm25_title_heading")
