"""Import every mapped table so Alembic sees the complete schema."""

from core.models import perspectives, queue, relay, replies, sources, worker
from core.models.base import Base

__all__ = ["Base", "relay", "queue", "worker", "replies", "sources", "perspectives"]
