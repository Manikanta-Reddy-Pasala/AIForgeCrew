"""Small text helpers."""


def title_case(text: str) -> str:
    """Upper-case the first letter of every word."""
    return " ".join(w[:1].upper() + w[1:] for w in text.split())
