from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.presentation import NEXT_PAGE, PREVIOUS_PAGE, shorten_label


PAGE_SIZE = 8


def buttons(pending, *, page=None):
    def button(label, action, value=0):
        return InlineKeyboardButton(text=label, callback_data=f'chapters:{pending.token}:{action}:{value}')

    if page is None:
        rows = [[button('Все главы', 'all'), button('Последняя глава', 'last')],
                [button('Выбрать диапазон', 'begin')]]
    else:
        chapters = pending.preview.chapters
        start = page * PAGE_SIZE
        action = 'start' if pending.range_start is None else 'end'
        rows = [[button(shorten_label(f'{chapter.index}. {chapter.title}'), action, index)]
                for index, chapter in enumerate(chapters[start:start + PAGE_SIZE], start)
                if pending.range_start is None or index >= pending.range_start]
        arrows = []
        first_page = (pending.range_start or 0) // PAGE_SIZE
        if page > first_page:
            arrows.append(button(PREVIOUS_PAGE, 'page', page - 1))
        if start + PAGE_SIZE < len(chapters):
            arrows.append(button(NEXT_PAGE, 'page', page + 1))
        if arrows:
            rows.append(arrows)
        rows.append([button('К выбору глав', 'home')])
    return InlineKeyboardMarkup(inline_keyboard=rows)
