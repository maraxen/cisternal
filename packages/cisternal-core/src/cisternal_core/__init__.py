"""Standard-library-only core package for Praxia / Bathos / Xtrax.

Platform support: **Unix-only** (POSIX ``fcntl.lockf`` locking and POSIX paths).
"""

from __future__ import annotations

__version__ = "0.1.0"
PLATFORM = "unix-only"

__all__ = ["PLATFORM", "__version__"]
