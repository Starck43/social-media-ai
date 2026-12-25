"""Public queue model and passive schema for existing foreign keys."""

from . import schema as _schema  # noqa: F401
from .job import Job

__all__ = ["Job"]
