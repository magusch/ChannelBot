"""Geographical validation and penalty logic for events."""
import logging
from typing import List, Optional
from sqlalchemy import text

from ...scoring import parse_breakdown

logger = logging.getLogger(__name__)


def is_coordinate_in_city(db, city_id: str, lon: float, lat: float) -> bool:
    """Check if (lon, lat) falls within any district boundary of city_id."""
    if not city_id or lon is None or lat is None:
        return False
    try:
        match = db.execute(
            text("""
                SELECT 1 FROM place_district
                WHERE city_id = :city_id AND boundary IS NOT NULL
                  AND ST_Within(ST_SetSRID(ST_Point(:lon, :lat), 4326), boundary)
                LIMIT 1
            """),
            {"city_id": city_id, "lon": lon, "lat": lat}
        ).scalar()
        return match is not None
    except Exception as e:
        logger.warning(f"Error checking coordinates in city: {e}")
        return True  # Fail open if DB geometry query fails


def check_and_penalize_event_geography(
    db,
    event,
    geo_client=None,
    penalty: int = -30,
) -> bool:
    """Validate whether an event is located within its assigned city.

    If the event is confirmed to be OUTSIDE the city:
    - Adds `geography_penalty = penalty` to `event.score_breakdown`.
    - Adjusts `event.score`.
    - Returns False (meaning invalid / outside).

    Returns True if inside the city or if location cannot be verified.
    """
    city_id = getattr(event, 'city_id', None)
    if not city_id:
        return True

    breakdown = parse_breakdown(event.score_breakdown) or {}
    if "geography_penalty" in breakdown and breakdown["geography_penalty"] < 0:
        # Already penalized
        return False

    lon, lat = None, None

    # Case 1: Event has a linked place with coordinates
    if getattr(event, 'place_id', None) and getattr(event, 'place', None):
        place = event.place
        if place.longitude is not None and place.latitude is not None:
            lon, lat = place.longitude, place.latitude

    # Case 2: No place coordinates, but address is present -> geocode on demand
    if lon is None:
        addr_str = (getattr(event, 'address', None) or '').strip()
        if not addr_str and getattr(event, 'place', None):
            addr_str = (getattr(event.place, 'place_address', None) or '').strip()

        if addr_str:
            if geo_client is None:
                try:
                    from .client import GeoClient
                    geo_client = GeoClient()
                except Exception as e:
                    logger.warning(f"Could not initialize GeoClient: {e}")
                    return True

            try:
                results = geo_client.geocode(addr_str, limit=1)
                if results:
                    best = results[0]
                    lon, lat = best.longitude, best.latitude
            except Exception as e:
                logger.debug(f"Geocoding failed for event {event.id} ({addr_str}): {e}")

    # If coordinates could not be obtained, we cannot conclusively say it is outside
    if lon is None or lat is None:
        return True

    # Validate against city district boundaries
    inside = is_coordinate_in_city(db, city_id, lon, lat)
    if not inside:
        logger.info(
            f"Event {event.id} ({event.title[:30]!r}) at ({lon}, {lat}) is OUTSIDE {city_id}. "
            f"Applying geography penalty of {penalty} points."
        )
        breakdown["geography_penalty"] = penalty
        base_total = breakdown.get("base_total")
        if base_total is not None:
            breakdown["base_total"] = max(0, min(100, int(base_total) + penalty))
        event.score_breakdown = breakdown
        event.score = max(0, min(100, (event.score or 0) + penalty))
        return False

    return True


def filter_candidate_events_geography(
    db,
    candidates: List,
    penalty: int = -30,
) -> List:
    """Filter candidates for promotion, penalizing events from outside the city."""
    geo_client = None
    valid_candidates = []

    for event in candidates:
        if geo_client is None:
            try:
                from .client import GeoClient
                geo_client = GeoClient()
            except Exception:
                pass

        is_inside = check_and_penalize_event_geography(
            db, event, geo_client=geo_client, penalty=penalty
        )
        if is_inside:
            valid_candidates.append(event)

    return valid_candidates
