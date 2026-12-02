"""Legacy 1/0 switch values remain valid config booleans."""

from __future__ import annotations

from helpers.config_helpers import validate_config_before_save


def test_star_resync_legacy_int_switch_does_not_block_save():
    assert validate_config_before_save({
        "single_detection": {
            "star_resync": {
                "write_file_tags": 1,
                "sync_navidrome": 0,
                "enabled": 1,
            }
        }
    }) is None


def test_star_resync_string_switch_is_still_rejected():
    message = validate_config_before_save({
        "single_detection": {
            "star_resync": {"write_file_tags": "yes"}
        }
    })
    assert message and "true or false" in message
