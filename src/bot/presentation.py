from unicodedata import category

from aiogram.exceptions import TelegramAPIError


PREVIOUS_PAGE = '← Назад'
NEXT_PAGE = 'Вперёд →'


def format_choice(value: str, selected: bool) -> str:
    return ('✅ ' if selected else '') + value.upper()


def shorten_label(text: str, limit: int = 64) -> str:
    """Keep combining marks, emoji sequences and flags with their base characters."""
    if len(text) <= limit:
        return text
    end = limit - 1
    while end:
        next_char = text[end]
        cp = ord(next_char)
        if next_char in '\u200c\u200d' or text[end - 1] == '\u200d' or category(next_char).startswith('M'):
            end -= 1
        elif 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F:
            end -= 1
        else:
            break
    if end and 0x1F1E6 <= ord(text[end]) <= 0x1F1FF:
        start = end
        while start and 0x1F1E6 <= ord(text[start - 1]) <= 0x1F1FF:
            start -= 1
        end -= (end - start) % 2
    return text[:end] + '…'


async def lookup_status(message, text):
    try:
        return await message.answer(text)
    except TelegramAPIError:
        return None


async def lookup_result(message, status, text, **kwargs):
    if status is not None:
        try:
            return await status.edit_text(text, **kwargs)
        except TelegramAPIError:
            pass
    return await message.answer(text, **kwargs)


async def clear_lookup_status(status):
    if status is not None:
        try:
            await status.delete()
        except TelegramAPIError:
            pass
