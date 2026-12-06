from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KnowledgeCatalogMySQL(Base):
    """Immutable metadata snapshot keyed by the candidate build ID."""

    __tablename__ = "knowledge_catalog"

    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    document: Mapped[dict] = mapped_column(JSON, nullable=False)
