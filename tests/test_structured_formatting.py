"""Message formatting structure: Telegram entities, reply quotes and rich blocks.

Telegram sends entity ranges in UTF-16 code units on the original text. MCP
sanitizes, strips and truncates that text before returning it, so raw offsets
cannot be copied. These tests pin the projection contract:

- plain text keeps its legacy shape (no new fields);
- `entities` / `caption_entities` carry Bot API entity types and UTF-16
  offsets that address the emitted text and caption;
- `reply_quote` keeps its own text, offset and entities, relative to the quote;
- `rich_message` carries the block tree and says whether it is complete;
- `formatting_incomplete` appears only when a projection lost information,
  and the exposed text is always kept.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from telegram_mcp import runtime
from telegram_mcp.formatting import BOT_API_ENTITY_TYPES, ENTITY_TYPES
from telegram_mcp.tools import messages
from sanitize import sanitize_user_content, sanitize_user_content_with_offsets

WHEN = datetime(2026, 11, 17, 14, 14, 10, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def structured_formatting(monkeypatch):
    monkeypatch.setenv("TELEGRAM_STRUCTURED_FORMATTING", "1")


def test_structure_is_opt_in(monkeypatch):
    monkeypatch.delenv("TELEGRAM_STRUCTURED_FORMATTING")
    msg = _message("abc", [types.MessageEntityBold(0, 3)])
    assert "entities" not in messages.message_to_dict(msg)
    assert " | formatting: " not in messages.format_message_line(msg)


def _message(text="", entities=None, *, media=None, rich_message=None, reply_to=None, **kw):
    """Minimal Telethon-like message carrying every field message_to_dict reads."""
    base = dict(
        id=101,
        sender=SimpleNamespace(first_name="Owner", last_name=None, title=None, username=None),
        sender_id=42,
        date=WHEN,
        message=text,
        entities=entities,
        media=media,
        photo=None,
        document=None,
        file=None,
        voice=None,
        video_note=None,
        video=None,
        audio=None,
        gif=None,
        sticker=None,
        contact=None,
        geo=None,
        web_preview=None,
        grouped_id=None,
        reactions=None,
        views=None,
        forwards=None,
        replies=None,
        buttons=None,
        action=None,
        ttl_period=None,
        out=False,
        reply_to=reply_to,
        fwd_from=None,
        via_bot_id=None,
        edit_date=None,
        pinned=False,
        rich_message=rich_message,
        forward=None,
        poll=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _reply(quote_text=None, quote_entities=None, quote_offset=None, reply_to_msg_id=100):
    return SimpleNamespace(
        reply_to_msg_id=reply_to_msg_id,
        quote_text=quote_text,
        quote_entities=quote_entities,
        quote_offset=quote_offset,
        forum_topic=False,
        reply_to_top_id=None,
    )


def _plain(text):
    return types.TextPlain(text=text)


def _nested_text():
    """'ab🌍cd': a=1, b=1, 🌍=2, c=1, d=1 UTF-16 units -> 'cd' starts at 4."""
    return "ab🌍cd"


def test_entity_type_table_covers_the_installed_schema():
    installed = {name for name in dir(types) if name.startswith("MessageEntity")}
    assert installed == set(ENTITY_TYPES)

    values = set(ENTITY_TYPES.values())
    assert values - BOT_API_ENTITY_TYPES == {
        "diff_insert",
        "diff_delete",
        "diff_replace",
        "unknown",
    }


# --- plain text keeps the legacy shape -------------------------------------


def test_plain_text_has_no_formatting_fields():
    record = messages.message_to_dict(_message("Обычный текст"))

    assert record["text"] == "Обычный текст"
    for key in (
        "formatting_contract",
        "entities",
        "caption_entities",
        "rich_message",
        "formatting_incomplete",
    ):
        assert key not in record


def test_plain_reply_quote_shape_is_unchanged():
    record = messages.message_to_dict(
        _message("ответ", reply_to=_reply("выделенный фрагмент", None, 7))
    )

    assert record["reply_quote"] == {"text": "выделенный фрагмент", "offset": 7}


# --- entities are Bot API types with UTF-16 offsets on the emitted text ----


@pytest.mark.parametrize(
    "entity, expected_type, metadata",
    [
        (types.MessageEntityBold(0, 4), "bold", {}),
        (types.MessageEntityItalic(0, 4), "italic", {}),
        (types.MessageEntityUnderline(0, 4), "underline", {}),
        (types.MessageEntityStrike(0, 4), "strikethrough", {}),
        (types.MessageEntitySpoiler(0, 4), "spoiler", {}),
        (types.MessageEntityCode(0, 4), "code", {}),
        (types.MessageEntityPre(0, 4, "python"), "pre", {"language": "python"}),
        (types.MessageEntityBlockquote(0, 4), "blockquote", {}),
        (
            types.MessageEntityBlockquote(0, 4, collapsed=True),
            "expandable_blockquote",
            {},
        ),
        (
            types.MessageEntityTextUrl(0, 4, "https://example.com"),
            "text_link",
            {"url": "https://example.com"},
        ),
        (types.MessageEntityUrl(0, 4), "url", {}),
        (types.MessageEntityEmail(0, 4), "email", {}),
        (types.MessageEntityPhone(0, 4), "phone_number", {}),
        (types.MessageEntityMention(0, 4), "mention", {}),
        (types.MessageEntityHashtag(0, 4), "hashtag", {}),
        (types.MessageEntityCashtag(0, 4), "cashtag", {}),
        (types.MessageEntityBotCommand(0, 4), "bot_command", {}),
        (types.MessageEntityMentionName(0, 4, 42), "text_mention", {"user_id": 42}),
        (types.MessageEntityBankCard(0, 4), "bank_card_number", {}),
        (types.MessageEntityDiffInsert(0, 4), "diff_insert", {}),
        (types.MessageEntityDiffDelete(0, 4), "diff_delete", {}),
        (types.MessageEntityDiffReplace(0, 4, "старое"), "diff_replace", {"old_text": "старое"}),
    ],
)
def test_entity_matrix_matches_bot_api_types(entity, expected_type, metadata):
    record = messages.message_to_dict(_message("тест", [entity]))

    assert record["formatting_contract"] == "telegram-formatting-v1"
    (projected,) = record["entities"]
    assert projected["type"] == expected_type
    assert (projected["offset"], projected["length"]) == (0, 4)
    for key, value in metadata.items():
        assert projected[key] == value
    assert "formatting_incomplete" not in record


def test_custom_emoji_carries_document_id_and_bot_api_alias():
    entity = types.MessageEntityCustomEmoji(0, 2, 5368324170671202286)

    record = messages.message_to_dict(_message("🍷", [entity]))

    (projected,) = record["entities"]
    assert projected["type"] == "custom_emoji"
    assert projected["document_id"] == "5368324170671202286"
    assert projected["custom_emoji_id"] == "5368324170671202286"


def test_formatted_date_carries_unix_time_and_bot_api_format():
    entity = types.MessageEntityFormattedDate(
        0,
        4,
        datetime(2026, 11, 17, 14, 14, tzinfo=timezone.utc),
        day_of_week=True,
        long_date=True,
        short_time=True,
    )

    record = messages.message_to_dict(_message("дата", [entity]))

    (projected,) = record["entities"]
    assert projected["type"] == "date_time"
    assert projected["unix_time"] == int(
        datetime(2026, 11, 17, 14, 14, tzinfo=timezone.utc).timestamp()
    )
    assert projected["date_time_format"] == "wDt"


def test_offsets_are_utf16_and_nesting_is_outer_first():
    # Outer bold covers the emoji and 'cd'; inner italic covers only 'cd'.
    outer = types.MessageEntityBold(0, 6)
    inner = types.MessageEntityItalic(4, 2)

    record = messages.message_to_dict(_message(_nested_text(), [inner, outer]))

    assert record["text"] == _nested_text()
    assert [(e["type"], e["offset"], e["length"]) for e in record["entities"]] == [
        ("bold", 0, 6),
        ("italic", 4, 2),
    ]


# --- sanitization, clipping and invalid ranges -----------------------------


def test_dropped_control_characters_shift_entity_offsets():
    # Raw 'ab\x00cd' with bold on 'cd' (offset 3); the NUL is stripped.
    entity = types.MessageEntityBold(3, 2)

    record = messages.message_to_dict(_message("ab\x00cd", [entity]))

    assert record["text"] == "abcd"
    assert record["entities"] == [{"type": "bold", "offset": 2, "length": 2}]

    assert "formatting_incomplete" not in record


def test_zero_width_character_does_not_split_an_entity():
    entity = types.MessageEntityItalic(0, 3)

    record = messages.message_to_dict(_message("a\u200bb", [entity]))

    assert record["text"] == "ab"
    assert record["entities"] == [{"type": "italic", "offset": 0, "length": 2}]

    assert record["formatting_incomplete"] is True
    assert "entity_partially_sanitized" in record["formatting_incomplete_reasons"]


def test_entity_after_emoji_keeps_utf16_offset():
    # 'ab🌍cd', bold on 'cd' -> UTF-16 offset 4, not Python index 4? both are 4.
    # Use a quote-less prefix with two astral emoji to separate the units.
    text = "🌍🌍bold"
    entity = types.MessageEntityBold(4, 4)

    record = messages.message_to_dict(_message(text, [entity]))

    assert record["entities"] == [{"type": "bold", "offset": 4, "length": 4}]


def test_range_splitting_a_surrogate_pair_is_rejected_not_shifted():
    # '🌍' occupies UTF-16 units 0-1; offset 1 starts inside the surrogate pair.
    entity = types.MessageEntityBold(1, 1)

    record = messages.message_to_dict(_message("🌍x", [entity]))

    assert record["text"] == "🌍x"
    assert record.get("entities", []) == []
    assert record["formatting_incomplete"] is True
    assert "invalid_entity_range" in record["formatting_incomplete_reasons"]


def test_range_outside_the_text_keeps_text_and_flags_unavailable_markup():
    entity = types.MessageEntityBold(99, 2)

    record = messages.message_to_dict(_message("короткий текст", [entity]))

    assert record["text"] == "короткий текст"
    assert record.get("entities", []) == []
    assert record["formatting_incomplete"] is True


def test_truncated_text_reports_clipped_entities_and_keeps_visible_text():
    text = "x" * 16384 + "ТАЙНА"
    entity = types.MessageEntityBold(16384, 5)

    record = messages.message_to_dict(_message(text, [entity]))

    assert record["text"].endswith("... [truncated]")
    assert "ТАЙНА" not in record["text"]
    assert record["formatting_incomplete"] is True
    reasons = record["formatting_incomplete_reasons"]
    assert "text_truncated" in reasons
    assert "entity_clipped" in reasons


def test_unknown_entity_type_keeps_text_and_marks_structure_incomplete():
    record = messages.message_to_dict(_message("текст", [types.MessageEntityUnknown(0, 5)]))

    assert record["text"] == "текст"
    (projected,) = record["entities"]
    assert projected["type"] == "unknown"
    assert record["formatting_incomplete"] is True
    assert any(
        "unknown_entity_type" in reason for reason in record["formatting_incomplete_reasons"]
    )


# --- media captions --------------------------------------------------------


def test_media_caption_exposes_entities_and_caption_entities():
    entity = types.MessageEntityBold(0, 5)

    record = messages.message_to_dict(_message("подпись", [entity], media=object()))

    assert record["text"] == "подпись"
    assert record["entities"] == [{"type": "bold", "offset": 0, "length": 5}]
    assert record["caption_entities"] == [{"type": "bold", "offset": 0, "length": 5}]


def test_link_preview_text_is_not_a_media_caption():
    entity = types.MessageEntityBold(0, 4)
    preview = SimpleNamespace(url="https://example.com")

    record = messages.message_to_dict(
        _message("ссылка", [entity], media=object(), web_preview=preview)
    )

    assert record["entities"] == [{"type": "bold", "offset": 0, "length": 4}]
    assert "caption_entities" not in record


def test_forward_metadata_is_not_rewritten_by_formatting():
    fwd = SimpleNamespace(date=None, from_name="Канал", channel_post=None, post_author=None)

    record = messages.message_to_dict(
        _message("переслано", [types.MessageEntityItalic(0, 8)], fwd_from=fwd)
    )

    assert record["forwarded"] == {"from_name": "Канал"}
    assert record["entities"] == [{"type": "italic", "offset": 0, "length": 8}]


# --- reply quotes are separate and quote-relative --------------------------


def test_reply_quote_entities_are_relative_to_the_quote():
    quote = "выделенный 🌍 фрагмент"
    # UTF-16 offset of 'фрагмент' inside the quote.
    prefix = "выделенный 🌍 "
    offset = len(prefix[:-1]) + 2  # emoji counts as two UTF-16 units
    entity = types.MessageEntityBold(offset, 8)

    quote_dict = messages.get_reply_quote(_message("ответ", reply_to=_reply(quote, [entity], 10)))

    assert quote_dict["text"] == quote
    assert quote_dict["offset"] == 10
    assert quote_dict["entities"] == [{"type": "bold", "offset": offset, "length": 8}]


def test_reply_quote_sanitization_is_recomputed_independently():
    # The parent offset stays as Telegram sent it; the entity follows the quote text.
    quote_entity = types.MessageEntityItalic(2, 2)

    record = messages.message_to_dict(
        _message(
            "ответ",
            reply_to=_reply("a\x00bc", [quote_entity], 3),
        )
    )

    assert record["reply_quote"]["offset"] == 3
    assert record["reply_quote"]["text"] == "abc"
    assert record["reply_quote"]["entities"] == [{"type": "italic", "offset": 1, "length": 2}]
    # The reply body itself has no top-level entities.
    assert "entities" not in record


def test_reply_quote_loss_is_visible_at_the_top_level():
    bad = types.MessageEntityBold(99, 3)

    record = messages.message_to_dict(_message("ответ", reply_to=_reply("коротко", [bad], 1)))

    assert record["reply_quote"]["formatting_incomplete"] is True
    assert record["formatting_incomplete"] is True
    assert any(
        reason.startswith("reply_quote:") for reason in record["formatting_incomplete_reasons"]
    )


# --- rich messages ---------------------------------------------------------


def _caption(text="", credit=""):
    return types.PageCaption(
        text=_plain(text) if text else types.TextEmpty(),
        credit=_plain(credit) if credit else types.TextEmpty(),
    )


def _cell(text):
    return types.PageTableCell(
        header=False,
        align_center=False,
        align_right=False,
        valign_middle=False,
        valign_bottom=False,
        text=_plain(text),
        colspan=None,
        rowspan=None,
    )


def _rich_blocks():
    return types.RichMessage(
        blocks=[
            types.PageBlockHeading1(text=_plain("Заголовок")),
            types.PageBlockList(
                items=[types.PageListItemText(text=_plain("пункт"), checkbox=None, checked=None)]
            ),
            types.PageBlockTable(
                title=types.TextEmpty(),
                rows=[types.PageTableRow(cells=[_cell("A"), _cell("B")])],
                bordered=True,
                striped=None,
                compact=None,
            ),
            types.PageBlockBlockquote(
                text=_plain("цитата"), caption=types.TextEmpty(), collapsed=True
            ),
            types.PageBlockBlockquoteBlocks(
                blocks=[types.PageBlockParagraph(text=_plain("блочная цитата"))],
                caption=types.TextEmpty(),
            ),
            types.PageBlockDetails(
                blocks=[types.PageBlockParagraph(text=_plain("скрытое"))],
                title=_plain("подробнее"),
                open=False,
            ),
            types.PageBlockPreformatted(text=_plain("print(1)"), language="python"),
            types.PageBlockPhoto(photo_id=7001, caption=_caption("под фото")),
        ],
        photos=[],
        documents=[],
    )


def test_rich_message_tree_covers_headings_lists_tables_quotes_and_nesting():
    record = messages.message_to_dict(_message("", rich_message=_rich_blocks()))

    tree = record["rich_message"]
    assert tree["complete"] is True
    assert "incomplete_reasons" not in tree
    assert [b["type"] for b in tree["blocks"]] == [
        "pageBlockHeading1",
        "pageBlockList",
        "pageBlockTable",
        "pageBlockBlockquote",
        "pageBlockBlockquoteBlocks",
        "pageBlockDetails",
        "pageBlockPreformatted",
        "pageBlockPhoto",
    ]
    assert tree["blocks"][0]["text"] == {"type": "textPlain", "text": "Заголовок"}
    assert tree["blocks"][1]["items"][0]["text"]["text"] == "пункт"
    assert [c["text"]["text"] for c in tree["blocks"][2]["rows"][0]["cells"]] == ["A", "B"]
    assert tree["blocks"][3]["collapsed"] is True
    assert tree["blocks"][3]["text"]["text"] == "цитата"
    assert tree["blocks"][4]["blocks"][0]["text"]["text"] == "блочная цитата"
    assert tree["blocks"][5]["blocks"][0]["text"]["text"] == "скрытое"
    assert tree["blocks"][6]["language"] == "python"
    assert tree["blocks"][7]["photo_id"] == "7001"
    assert tree["blocks"][7]["caption"]["text"]["text"] == "под фото"
    # The legacy text field still carries the flattened body.
    assert "Заголовок" in record["text"]
    assert record["rich"] is True
    assert "formatting_incomplete" not in record


def test_rich_text_nodes_keep_links_and_custom_emoji():
    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(
                text=types.TextConcat(
                    texts=[
                        _plain("ссылка "),
                        types.TextUrl(
                            text=_plain("пример"), url="https://example.com", webpage_id=0
                        ),
                        types.TextCustomEmoji(document_id=5368324170671202286, alt="🍷"),
                    ]
                )
            )
        ],
        photos=[],
        documents=[],
    )

    tree = messages.message_to_dict(_message("", rich_message=rich))["rich_message"]

    items = tree["blocks"][0]["text"]["items"]
    assert items[1] == {
        "type": "textUrl",
        "text": {"type": "textPlain", "text": "пример"},
        "url": "https://example.com",
    }
    assert items[2]["type"] == "textCustomEmoji"
    assert items[2]["document_id"] == "5368324170671202286"
    assert items[2]["text"] == "🍷"


def test_unknown_rich_block_keeps_exposed_text_and_marks_incomplete():
    class PageBlockFutureThing:
        def __init__(self):
            self.text = _plain("видимый текст")

    rich = types.RichMessage(
        blocks=[PageBlockFutureThing(), types.PageBlockParagraph(text=_plain("обычный"))],
        photos=[],
        documents=[],
    )

    record = messages.message_to_dict(_message("", rich_message=rich))

    tree = record["rich_message"]
    assert tree["complete"] is False
    assert any("unknown_block" in reason for reason in tree["incomplete_reasons"])
    assert tree["blocks"][0]["plain_text"] == "видимый текст"
    assert "видимый текст" in record["text"]
    assert record["formatting_incomplete"] is True


def test_unknown_rich_block_collects_text_nested_in_its_blocks():
    class PageBlockFutureWrapper:
        def __init__(self):
            self.blocks = [types.PageBlockParagraph(text=_plain("вложенный текст"))]

    rich = types.RichMessage(
        blocks=[PageBlockFutureWrapper()],
        photos=[],
        documents=[],
    )

    tree = messages.message_to_dict(_message("", rich_message=rich))["rich_message"]

    assert tree["blocks"][0]["plain_text"] == "вложенный текст"
    assert tree["complete"] is False


def test_unknown_rich_text_node_keeps_its_text():
    class TextFuture(types.TLObject):
        def __init__(self):
            self.text = _plain("футуристично")

    rich = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(text=types.TextConcat(texts=[_plain("a "), TextFuture()]))
        ],
        photos=[],
        documents=[],
    )

    record = messages.message_to_dict(_message("", rich_message=rich))

    node = record["rich_message"]["blocks"][0]["text"]["items"][1]
    assert node["unknown"] is True
    assert node["plain_text"] == "футуристично"
    assert record["rich_message"]["complete"] is False


def test_rich_message_marks_partial_payload():
    rich = types.RichMessage(
        blocks=[types.PageBlockParagraph(text=_plain("часть"))], photos=[], documents=[], part=True
    )

    tree = messages.message_to_dict(_message("", rich_message=rich))["rich_message"]

    assert tree["complete"] is False
    assert "partial_payload" in tree["incomplete_reasons"]
    assert tree["partial"] is True


# --- production routes -----------------------------------------------------


def _patch_reader(monkeypatch, client, entity=None):
    async def resolve(chat_id, cl):
        return entity or SimpleNamespace(id=123)

    monkeypatch.setattr(messages, "get_client", lambda account=None: client)
    monkeypatch.setattr(messages, "resolve_entity", resolve)
    monkeypatch.setattr(messages, "is_chat_allowlist_enabled", lambda: False)
    monkeypatch.setattr(messages, "ensure_connected", _noop_async)
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", _noop_async)


async def _noop_async(*args, **kwargs):
    return None


@pytest.mark.asyncio
async def test_search_messages_route_carries_entities(monkeypatch):
    client = SimpleNamespace(
        get_messages=_returning([_message("найдено", [types.MessageEntityBold(0, 6)])])
    )
    _patch_reader(monkeypatch, client)

    payload = json.loads(
        await messages.search_messages(chat_id=123, query="найдено", account="test")
    )

    assert payload["results"][0]["entities"] == [{"type": "bold", "offset": 0, "length": 6}]


@pytest.mark.asyncio
async def test_get_history_route_carries_caption_entities(monkeypatch):
    client = SimpleNamespace(
        get_messages=_returning(
            [_message("подпись", [types.MessageEntityItalic(0, 7)], media=object())]
        )
    )
    _patch_reader(monkeypatch, client)

    payload = json.loads(await messages.get_history(chat_id=123, limit=10, account="test"))

    assert payload["results"][0]["caption_entities"][0]["type"] == "italic"


@pytest.mark.asyncio
async def test_search_global_route_carries_entities(monkeypatch):
    _patch_reader(monkeypatch, SimpleNamespace())
    monkeypatch.setattr(messages, "get_client", lambda account=None: None)

    msg = _message(
        "найдено",
        [types.MessageEntityBold(0, 6)],
        peer_id=types.PeerChannel(123),
    )

    async def fake_chunk(cl, query, offset, limit):
        return [(msg, SimpleNamespace(id=123, title="Chat"))], None

    monkeypatch.setattr(messages, "_search_global_chunk", fake_chunk)

    payload = json.loads(
        await messages.search_global(query="найдено", page_size=10, account="test")
    )

    assert payload["results"][0]["entities"] == [{"type": "bold", "offset": 0, "length": 6}]


@pytest.mark.asyncio
async def test_legacy_line_page_keeps_its_text_output(monkeypatch):
    client = SimpleNamespace(
        get_messages=_returning([_message("жирный", [types.MessageEntityBold(0, 6)])])
    )
    _patch_reader(monkeypatch, client)
    monkeypatch.setattr(messages.transcription, "prefetch_transcripts", _noop_async)

    output = await messages.get_messages(chat_id=123, page=1, page_size=10, account="test")

    assert output.endswith("| Message: жирный")
    assert not output.startswith("{")
    metadata = json.loads(output.rsplit(" | Message: ", 1)[0].split(" | formatting: ", 1)[1])
    assert metadata["entities"] == [{"type": "bold", "offset": 0, "length": 6}]


@pytest.mark.asyncio
async def test_message_context_parent_message_carries_formatting(monkeypatch):
    parent = _message("родитель", [types.MessageEntityBold(0, 8)])
    parent.id = 10
    reply = _message(
        "ответ",
        reply_to=_reply("родитель", [types.MessageEntityBold(0, 8)], 0, reply_to_msg_id=10),
    )
    reply.id = 11

    class Client:
        async def get_messages(self, chat, **kwargs):
            if kwargs.get("ids") == 10:
                return parent
            if kwargs.get("ids") == 11:
                return reply
            if kwargs.get("min_id") == 11:
                return []
            return []

    _patch_reader(monkeypatch, Client())

    payload = json.loads(
        await messages.get_message_context(
            chat_id=123, message_id=11, context_size=0, account="test"
        )
    )
    record = payload["results"][0]

    assert record["reply_quote"]["entities"][0]["type"] == "bold"
    assert record["replied_message"]["entities"] == [{"type": "bold", "offset": 0, "length": 8}]


@pytest.mark.asyncio
async def test_export_route_writes_entities_to_the_import_file(monkeypatch, tmp_path):
    out = tmp_path / "history.json"

    async def fake_path(raw_path, default_filename, ctx, tool_name):
        return Path(raw_path), None

    client = SimpleNamespace(
        get_messages=_returning([_message("экспорт", [types.MessageEntityUnderline(0, 7)])])
    )
    _patch_reader(monkeypatch, client)
    monkeypatch.setattr(messages, "_resolve_writable_file_path", fake_path)
    monkeypatch.setattr(runtime, "clients", {"default": client})

    await messages.export_chat_history(
        chat_id=123, output_path=str(out), resume=False, account="test"
    )

    stored = json.loads(out.read_text())
    (chat,) = stored["chats"].values()
    assert chat["messages"][0]["entities"] == [{"type": "underline", "offset": 0, "length": 7}]


def test_service_message_stays_text_only():
    action = types.MessageActionPinMessage()
    record = messages.message_to_dict(_message("", action=action))

    assert record["action"] == "MessageActionPinMessage"
    assert "entities" not in record
    assert "formatting_incomplete" not in record


# --- sanitizer offset map --------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "plain",
        "ab\x00cd",
        "a\u200bb",
        "🌍🌍bold",
        "a\n\n\n\nb",
        "  padded  ",
        "x" * 5000,
        "смесь 🌍 \x00 \u200b текста",
    ],
)
def test_offset_map_reproduces_the_sanitizer_exactly(raw):
    text, offsets, _covered, _truncated = sanitize_user_content_with_offsets(raw)

    assert text == sanitize_user_content(raw)
    assert len(offsets) == len(raw) + 1
    assert offsets == sorted(offsets)
    assert offsets[-1] <= len(text.encode("utf-16-le")) // 2


def _returning(value):
    async def fake(*args, **kwargs):
        return value

    return fake


def test_legacy_page_formatted_line_retains_message_and_has_structured_quote():
    raw = _message(
        "Чужой тезис\nСвой ответ",
        [types.MessageEntityBlockquote(0, 11)],
        reply_to=_reply("уточнение", [types.MessageEntityBold(0, 9)], 11),
    )
    line = messages.format_message_line(raw)
    head, text = line.rsplit(" | Message: ", 1)
    assert text == r"Чужой тезис\nСвой ответ"
    structure = json.loads(head.rsplit(" | formatting: ", 1)[1])
    assert structure["entities"][0]["type"] == "blockquote"
    assert structure["reply_quote"]["entities"][0]["type"] == "bold"
    assert structure["reply_quote"]["text"] == "уточнение"


def test_rich_hashtag_is_projected_as_known_inbound_node():
    node = types.TextHashtag(types.TextPlain("#tag"))
    tree = runtime.rich_message_tree(types.RichMessage([types.PageBlockParagraph(node)], [], []))
    assert tree["complete"]
    assert tree["blocks"][0]["text"] == {
        "type": "textHashtag",
        "text": {"type": "textPlain", "text": "#tag"},
    }


def test_web_preview_keeps_body_entities_without_caption():
    preview = types.WebPageEmpty(id=1)
    message = messages.message_to_dict(
        _message(
            "ссылка",
            [types.MessageEntityTextUrl(0, 6, "https://example.org")],
            media=types.MessageMediaWebPage(webpage=preview),
            web_preview=preview,
        )
    )
    assert message["entities"][0]["type"] == "text_link"
    assert "caption_entities" not in message


def test_zero_length_limit_keeps_legacy_truncation_marker():
    assert sanitize_user_content("sample", max_length=0) == "... [truncated]"


def test_cross_chat_quote_retains_origin_without_a_same_chat_reply():
    reply = _reply("выделенный фрагмент", [types.MessageEntityBold(0, 10)], 2, reply_to_msg_id=8)
    reply.reply_to_peer_id = types.PeerChannel(123)
    raw = _message("ответ", reply_to=reply, chat_id=42)
    record = messages.message_to_dict(raw)
    assert "reply_to" not in record
    assert record["reply_quote"]["origin"] == {"chat_id": -1000000000123, "message_id": 8}
