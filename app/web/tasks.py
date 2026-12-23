"""Task router and job presenters. Historical forms are test fixtures only."""

# Route modules register endpoints on the shared router as they import.
# Keep their registration order stable; sorting these imports changes it.
# isort: off
from .task_shared import *
from .task_presenters import *
from .task_create_routes import *
from .task_routes import *

# isort: on

__all__ = [name for name in globals() if not name.startswith("__")]
