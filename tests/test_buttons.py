from types import SimpleNamespace

from telethon import Button, TelegramClient
from telethon.extensions import BinaryReader
from telethon.tl import types

from src.command import inner
from src.command.inner.utils import arrange_grid, copy_button, disabled_button, get_lang_buttons, get_page_buttons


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
    assert isinstance(page_row[1].type, types.InlineButtonTypeDisabled)  # the counter does nothing when tapped
    assert page_row[1].text == '1 / 3 (25)'
    assert isinstance(parsed.rows[-1].buttons[0].type, types.InlineButtonTypeSwitchInline)


def test_force_reply_markup():
    markup = TelegramClient.build_reply_markup(Button.force_reply(single_use=True, selective=True, placeholder='url'))
    assert isinstance(markup, types.ReplyKeyboardForceReply)
    assert bytes(BinaryReader(bytes(markup)).tgread_object()) == bytes(markup)


def round_trip(markup):
    assert bytes(BinaryReader(bytes(markup)).tgread_object()) == bytes(markup)


def test_menu_buttons_mix_with_inline_ones():
    markup = TelegramClient.build_reply_markup((
        (Button.inline('go', 'm:h', style='primary'), disabled_button('✓ current')),
        (copy_button('copy', '-1001234567890'), Button.url('open', 'https://t.me/x?start=g1')),
    ))
    assert isinstance(markup, types.ReplyInlineMarkup)
    round_trip(markup)
    assert isinstance(markup.rows[1].buttons[0].type, types.InlineButtonTypeCopy)
    assert copy_button('copy', 'x' * 256) is not None
    assert copy_button('copy', 'x' * 257) is None and copy_button('copy', '') is None  # Telegram would reject it


def test_request_peer_keyboard():
    rights = types.ChatAdminRights(post_messages=True, edit_messages=True, delete_messages=True)
    markup = types.ReplyKeyboardMarkup(rows=[
        types.KeyboardButtonRow([types.KeyboardButton('Pick a channel', types.InputButtonTypeRequestPeer(
            button_id=(2**28 - 1) << 3 | 4 | 1, max_quantity=1, name_requested=True, username_requested=True,
            peer_type=types.RequestPeerTypeBroadcast(bot_admin_rights=rights)))]),
        types.KeyboardButtonRow([types.KeyboardButton('✖️ Cancel', types.ButtonTypeDefault())]),
    ], resize=True, single_use=True, placeholder='Choose a chat')
    assert TelegramClient.build_reply_markup(markup) is markup  # a ready markup is passed through
    round_trip(markup)
    group = types.RequestPeerTypeChat(bot_admin_rights=types.ChatAdminRights(manage_topics=True, delete_messages=True))
    round_trip(types.KeyboardButtonRow([types.KeyboardButton('g', types.InputButtonTypeRequestPeer(
        button_id=2, max_quantity=1, peer_type=group))]))


async def test_sub_list_marks_paused_and_ends_with_home(monkeypatch):
    subs = [SimpleNamespace(id=1, title='Active', state=1, feed=None),
            SimpleNamespace(id=2, title=None, state=0, feed=SimpleNamespace(title='Paused'))]

    async def get_sub_list_by_page(*_, **__):
        return 1, 3, subs, 25

    monkeypatch.setattr(inner.utils, 'get_sub_list_by_page', get_sub_list_by_page)
    rows = await inner.utils.get_sub_choosing_buttons(-1001, 1, 'set', 'get_set_page', lang='en', tail='%1')
    assert [b.text for b in rows[0] + rows[1]] == ['Active', '⏸ Paused']
    assert rows[1][0].type.data == b'set=2|1%1'
    assert isinstance(rows[2][1].type, types.InlineButtonTypeDisabled)
    assert [(b.text, b.type.data) for b in rows[3]] == [('🏠 Menu', b'm:h%1')]
