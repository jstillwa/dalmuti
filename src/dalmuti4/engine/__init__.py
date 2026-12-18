"""The game engine: pure rules, no storage and no platform SDK.

This package is the seam req~q.maintainability~1 protects. An import of
`..store` or a platform library from anywhere in here is a build failure, not a
style preference.
"""

from __future__ import annotations
