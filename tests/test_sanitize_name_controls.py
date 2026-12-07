"""A tab in a display name breaks the " | " field layout, like a newline does.

`sanitize_name` collapses newlines into a space because names must be
single-line. A tab is the other whitespace control the sanitizer lets through,
and it survived, so a chat title or sender name containing one produced a line
whose fields no longer matched the format.
"""

from sanitize import sanitize_name


def test_a_tab_in_a_name_becomes_a_space():
    assert sanitize_name("Ann\tSmith") == "Ann Smith"


def test_a_tab_between_spaces_collapses():
    assert sanitize_name("Ann \t Smith") == "Ann Smith"


def test_newlines_still_collapse():
    assert sanitize_name("Ann\nSmith") == "Ann Smith"


def test_a_name_without_controls_is_untouched():
    assert sanitize_name("Ann Smith") == "Ann Smith"
