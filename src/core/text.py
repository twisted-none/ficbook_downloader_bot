def is_printable_text(value: str) -> bool:
    """Accept joiners and emoji tags alongside printable user text."""
    return all(ch.isprintable() or ch in '\u200c\u200d' or 0xE0020 <= ord(ch) <= 0xE007F for ch in value)
