"""Star Rating Engine V2.

Public entry points live in :mod:`services.popularity.rating_v2.service`.
The engine itself is pure and DB-free so every rule can be unit tested.
"""

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library

__all__ = ["get_rating_v2_config", "rate_library"]
