"""Persistent per-terminal fences, counters, boot retirement and bounded queues."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from core.models.base import Base


class CameraAuthority(Base):
    @declared_attr.directive
    def __tablename__(cls) -> str:
        return "tb_camera_authorities"

    sn: Mapped[str] = mapped_column(String(), primary_key=True)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False)
    issuer_context: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    owner: Mapped[str | None] = mapped_column(String(128))
    owner_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )


class CameraHistory(Base):
    """Bounded by the authority's two ordered ID lists, under the same row lock."""

    @declared_attr.directive
    def __tablename__(cls) -> str:
        return "tb_camera_history"

    sn: Mapped[str] = mapped_column(
        ForeignKey("tb_camera_authorities.sn"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    key: Mapped[str] = mapped_column(String(36), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
