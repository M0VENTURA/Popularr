"""Legacy 1/0 switch values remain valid config booleans."""

from __future__ import annotations

from helpers.config_helpers import validate_config_before_save


def test_star_resync_legacy_int_switch_does_not_block_save():
    """The keys stay valid config even though the page no longer offers them."""
    assert validate_config_before_save({
        "single_detection": {
            "star_resync": {
                "write_file_tags": 1,
                "sync_navidrome": 0,
                "enabled": 1,
            }
        }
    }) is None


def test_rating_v2_apply_switch_rejects_a_non_boolean_string():
    """The live V2 write switches keep the same strictness."""
    message = validate_config_before_save({
        "rating_v2": {"apply": {"write_file_tags": "yes"}}
    })
    assert message and "true or false" in message
