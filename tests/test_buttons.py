from telethon import Button, TelegramClient
from telethon.extensions import BinaryReader
from telethon.tl import types

from src.command.inner.utils import arrange_grid, get_lang_buttons, get_page_buttons


def test_inline_markup_serializes_on_layer_229():
    subs = [Button.inline(f'sub {i}', data=f'unsub={i}|1') for i in range(5)]
    lang_buttons, _ = get_lang_buttons(callback='set_lang')
    buttons = (
        arrange_grid(to_arrange=subs, columns=2, rows=12)
        + lang_buttons
        + (tuple(get_page_buttons(1, 3, 'get_list_page', total_count=25, lang='en')),)
        + ((Button.switch_inline('share', query='q', same_peer=True),),)
    )

    markup = TelegramClient.build_reply_markup(buttons)

    assert isinstance(markup, types.ReplyInlineMarkup)
    parsed = BinaryReader(bytes(markup)).tgread_object()
    assert bytes(parsed) == bytes(markup)  # flags read back as False instead of None, the wire is the same
    assert all(isinstance(row, types.KeyboardInlineButtonRow) for row in parsed.rows)
    first = parsed.rows[0].buttons[0]
    assert isinstance(first, types.KeyboardInlineButton)
    assert isinstance(first.type, types.InlineButtonTypeCallback)
    assert (first.text, first.type.data) == ('sub 0', b'unsub=0|1')
    assert [b.text for b in parsed.rows[0].buttons] == ['sub 0', 'sub 1']
    page_row = parsed.rows[-2].buttons
    assert page_row[0].type.data == b'null' and page_row[2].type.data == b'get_list_page|2'
    assert isinstance(parsed.rows[-1].buttons[0].type, types.InlineButtonTypeSwitchInline)


def test_force_reply_markup():
    markup = TelegramClient.build_reply_markup(Button.force_reply(single_use=True, selective=True, placeholder='url'))
    assert isinstance(markup, types.ReplyKeyboardForceReply)
    assert bytes(BinaryReader(bytes(markup)).tgread_object()) == bytes(markup)
