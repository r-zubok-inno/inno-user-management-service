from src.repositories.admin import like_pattern


def test__like_pattern__escapes_wildcards_and_wraps() -> None:
    assert like_pattern("50%_a\\b") == "%50\\%\\_a\\\\b%"
