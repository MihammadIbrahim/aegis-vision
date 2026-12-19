"""Person Search (requirements Section 16; Org Admin page 7, Supervisor page 7; decision D-024).

A search compares a reference (an uploaded photo, or a person a camera observed) with the appearance
vectors the vision workers recorded in the chosen period and cameras of the campus. Results are
*resemblances*: LIKELY_MATCH or UNCERTAIN by similarity; weaker ones are not shown. Staff review each
result. Only a LIKELY_MATCH can be marked a VERIFIED_MATCH, and that still means "the reviewer judged
it the same person", never a confirmed identity or an accusation. The limits of every search are kept
with it: cameras offline or without Re-ID, and periods without observations.

False-match guards (decision D-031 hardening): a worker records many observations of one track, so results are first
reduced to the closest observation per (camera, track) (``best_per_track``) - one person walking past one camera is
one result, never ten. A LIKELY_MATCH then also needs **no rival**: no other result within ``margin`` similarity that
the model does not consider the same person (``margin_bands``). The reference halfway between two different-looking
people is UNCERTAIN for both; the same person seen by two cameras is not a rival of itself.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from src.domain.exceptions.domain_errors import Conflict


class Band(StrEnum):
    LIKELY_MATCH = "LIKELY_MATCH"
    UNCERTAIN = "UNCERTAIN"


class Review(StrEnum):
    PENDING = "PENDING"
    VERIFIED_MATCH = "VERIFIED_MATCH"
    NOT_A_MATCH = "NOT_A_MATCH"


def band_for(similarity: float, likely: float, uncertain: float) -> Band | None:
    if similarity >= likely:
        return Band.LIKELY_MATCH
    if similarity >= uncertain:
        return Band.UNCERTAIN
    return None


def best_per_track(results: Sequence[Any]) -> list[Any]:
    """``results``: ``(Observation, ..., similarity)`` tuples (the similarity last). Keeps the most similar observation
    of each (camera, track), most similar first; ties keep the given order."""
    ordered = sorted(results, key=lambda row: -float(row[-1]))
    seen: set[tuple[UUID, int]] = set()
    kept = []
    for row in ordered:
        key = (row[0].camera_id, row[0].track_id)
        if key not in seen:
            seen.add(key)
            kept.append(row)
    return kept


def rivals_to_check(similarities: Sequence[float], likely: float, margin: float) -> list[int]:
    """Indices whose vectors ``margin_bands`` needs: every LIKELY result that has another result within ``margin``,
    and those other results. Empty when no LIKELY result has a close neighbour (no vector is fetched)."""
    if margin <= 0:
        return []
    needed: set[int] = set()
    for i, similarity in enumerate(similarities):
        if similarity < likely:
            continue
        close = [j for j, other in enumerate(similarities) if j != i and other > similarity - margin]
        if close:
            needed.add(i)
            needed.update(close)
    return sorted(needed)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b, strict=True)))


def margin_bands(
    similarities: Sequence[float],
    vectors: Sequence[Sequence[float] | None],
    likely: float,
    uncertain: float,
    margin: float,
) -> list[Band | None]:
    """The band of each result with the margin rule: a LIKELY_MATCH becomes UNCERTAIN when another result scores
    within ``margin`` of it (or higher) and the two are not the same person to the model (their own similarity is
    below ``likely``). A result whose vector is unknown counts as a rival (the safe side)."""
    out: list[Band | None] = []
    for i, similarity in enumerate(similarities):
        band = band_for(similarity, likely, uncertain)
        if band is Band.LIKELY_MATCH and margin > 0:
            own = vectors[i]
            for j, other in enumerate(similarities):
                if j == i or other <= similarity - margin:
                    continue
                rival = vectors[j]
                if own is None or rival is None or _dot(own, rival) < likely:
                    band = Band.UNCERTAIN
                    break
        out.append(band)
    return out


def check_review(band: Band, review: Review) -> None:
    if review is Review.VERIFIED_MATCH and band is not Band.LIKELY_MATCH:
        raise Conflict("An uncertain result cannot be marked as a verified match.", code="UNCERTAIN_CANNOT_BE_VERIFIED")


@dataclass(frozen=True, slots=True)
class Observation:
    id: UUID
    camera_id: UUID
    camera_name: str
    location_label: str | None
    track_id: int
    observed_at: datetime
    quality: float | None
    has_crop: bool
    model_version: str
    camera_code: str | None = None  # the location-based Camera ID at that time (D-029); None while unassigned


@dataclass(frozen=True, slots=True)
class Limitation:
    camera_id: UUID | None
    camera_name: str
    issue: str  # CAMERA_OFFLINE | REID_OFF | NO_OBSERVATIONS
    detail: str | None = None
    camera_code: str | None = None  # the location-based Camera ID at that time (D-029); None while unassigned


@dataclass(frozen=True, slots=True)
class Candidate:
    id: UUID
    search_id: UUID
    rank: int
    observation_id: UUID | None
    camera_id: UUID | None
    camera_name: str
    location_label: str | None
    track_id: int | None
    observed_at: datetime
    similarity: float
    band: Band
    has_crop: bool
    review: Review
    reviewed_by_name: str | None
    reviewed_at: datetime | None
    review_note: str | None
    incident_id: UUID | None
    incident_number: int | None
    evidence_id: UUID | None
    crop_path: str | None = None
    camera_code: str | None = None  # the location-based Camera ID at that time (D-029); None while unassigned


@dataclass(frozen=True, slots=True)
class PersonSearch:
    id: UUID
    kind: str  # PHOTO | OBSERVATION
    reference_observation_id: UUID | None
    has_reference: bool
    period_from: datetime
    period_to: datetime
    camera_ids: list[UUID]
    model_version: str | None
    candidate_count: int
    searched_observations: int
    limitations: list[Limitation]
    note: str | None
    incident_id: UUID | None
    created_by_name: str
    created_at: datetime
    candidates: list[Candidate] = field(default_factory=list)
    reference_path: str | None = None
