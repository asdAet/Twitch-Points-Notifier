"""Thin Telegram re-export of the shared archive confirmation rules."""
from app.services.archives import (
    CONFIRMATION_KEY,
    CONFIRMATION_TTL_SECONDS,
    clear_confirmation as clear,
    confirmation_active,
    confirmation_valid,
    confirmed_entries,
    parse_entries,
    read_confirmation,
    store_confirmation,
    validate_archive_entries,
)

__all__ = [
    'CONFIRMATION_KEY', 'CONFIRMATION_TTL_SECONDS', 'clear',
    'confirmation_active', 'confirmation_valid', 'confirmed_entries',
    'parse_entries', 'read_confirmation', 'store_confirmation',
    'validate_archive_entries',
]
