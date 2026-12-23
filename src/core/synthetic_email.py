from uuid import uuid7

# `.invalid` is reserved (RFC 2606): no mail can be delivered there, and `EmailStr` rejects it on
# input, so nobody can register or reset a password with such an address.
_DOMAIN = "@users.invalid"


def new_child_email() -> str:
    """Placeholder for a child login without a mailbox: `users.email` is NOT NULL and unique."""
    return f"child+{uuid7()}{_DOMAIN}"


def is_synthetic_email(email: str) -> bool:
    return email.endswith(_DOMAIN)
