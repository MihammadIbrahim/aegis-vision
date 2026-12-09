"""A camera's MAC address (decision D-029).

Input and search accept colons (``A4:14:37:2B:9C:01``), dashes (``A4-14-37-2B-9C-01``) and any mix of upper and
lower case. Everything is stored and compared in one canonical form: upper case, colon-separated
(``A4:14:37:2B:9C:01``). The address is unique per campus (database index ``uq_cameras_mac``).
"""

import re

from src.domain.exceptions.domain_errors import ValidationFailed

# Six pairs of hex digits with one separator used throughout: all colons or all dashes.
_MAC = re.compile(r"^[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}$")
CANONICAL = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")
# A search for part of an address: hex digits with colons or dashes between them.
_PARTIAL = re.compile(r"^[0-9A-Fa-f]{1,2}(?:[:-][0-9A-Fa-f]{0,2})*$")


def normalize_mac(value: str) -> str:
    """The canonical ``AA:BB:CC:DD:EE:FF`` form, or ``ValidationFailed`` (422 INVALID_MAC_ADDRESS)."""
    text = value.strip()
    if not _MAC.match(text):
        raise ValidationFailed(
            "Enter the MAC address as six pairs of hex digits separated by colons or dashes, "
            "for example A4:14:37:2B:9C:01.",
            code="INVALID_MAC_ADDRESS",
        )
    return text.replace("-", ":").upper()


def mac_search_term(text: str) -> str | None:
    """What a search box entry means as (part of) a MAC address, in canonical form; None when it cannot be one.

    ``a4-14-37`` finds ``A4:14:37:2B:9C:01``. A single run of letters or digits without a separator is left to
    the ordinary text search (it could equally be part of a name or a Camera ID)."""
    term = text.strip()
    if not term or not _PARTIAL.match(term) or not any(c in term for c in ":-"):
        return None
    return term.replace("-", ":").upper()
