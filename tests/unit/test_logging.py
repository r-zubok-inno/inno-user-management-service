from src.core.logging import redact_pii


def test__redact_pii__masks_sensitive_keys_recursively() -> None:
    event: dict[str, object] = {
        "event": "login",
        "email": "player@example.com",
        "Authorization": "Bearer abc",
        "nested": {"phone": "123", "keep": "visible", "items": [{"refresh_token": "t"}]},
        "user_id": "<USER_ID>",
    }

    assert redact_pii(None, "info", event) == {
        "event": "login",
        "email": "[REDACTED]",
        "Authorization": "[REDACTED]",
        "nested": {
            "phone": "[REDACTED]",
            "keep": "visible",
            "items": [{"refresh_token": "[REDACTED]"}],
        },
        "user_id": "<USER_ID>",
    }
