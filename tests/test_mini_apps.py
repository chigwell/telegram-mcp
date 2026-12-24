"""open_mini_app, without Telegram connections."""

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from telegram_mcp import runtime
from telegram_mcp.tools import messages, mini_apps

BOT_ID = 4242
ACCOUNT_ID = 777
APP_ID = 31
QUERY_ID = -8765432109876543210
APP_URL = "https://example.test/mini#tgWebAppData=signed-secret"
BUTTON_URL = "https://example.test/button"
MENU_URL = "https://example.test/menu"
OPENING = (
    functions.messages.RequestMainWebViewRequest,
    functions.messages.RequestAppWebViewRequest,
    functions.messages.RequestWebViewRequest,
    functions.messages.RequestSimpleWebViewRequest,
)
SOURCES = {
    "main": {},
    "menu": {},
    "app": {"app": "shop"},
    "button": {"button_index": 0},
}


def _bot(**kwargs):
    fields = {"bot": True, "username": "some_bot", "access_hash": 5, **kwargs}
    return types.User(id=BOT_ID, **fields)


def _inline(button_type):
    button = types.KeyboardInlineButton(text="Open", type=button_type)
    return types.ReplyInlineMarkup(rows=[types.KeyboardInlineButtonRow(buttons=[button])])


def _keyboard():
    button = types.KeyboardButton(
        text="Open form", type=types.ButtonTypeSimpleWebView(url=BUTTON_URL)
    )
    return types.ReplyKeyboardMarkup(rows=[types.KeyboardButtonRow(buttons=[button])])


def _app(inactive=None, request_write_access=None):
    app = types.BotApp(
        id=APP_ID,
        access_hash=9,
        short_name="shop",
        title="Sample Shop",
        description="",
        photo=types.PhotoEmpty(id=0),
        hash=1,
    )
    return types.messages.BotApp(
        app=app, inactive=inactive, request_write_access=request_write_access
    )


def _client(monkeypatch, markup=None, menu=None, query_id=None, entity=None, app=None):
    """A client mock behind the real resolver, so the chat policy runs as in production."""

    async def call(request):
        if isinstance(request, functions.messages.GetBotAppRequest):
            return app or _app()
        if isinstance(request, functions.users.GetFullUserRequest):
            menu_button = menu or types.BotMenuButton(text="Menu", url=MENU_URL)
            bot_info = SimpleNamespace(menu_button=menu_button)
            return SimpleNamespace(full_user=SimpleNamespace(bot_info=bot_info))
        return types.WebViewResultUrl(url=APP_URL, query_id=query_id)

    client = AsyncMock(side_effect=call)
    client.get_entity.return_value = entity or _bot()
    client.get_input_entity.return_value = types.InputPeerUser(BOT_ID, 5)
    client.get_me.return_value = types.InputPeerUser(ACCOUNT_ID, 1)
    markup = markup or _inline(types.InlineButtonTypeWebView(url=BUTTON_URL))
    message = SimpleNamespace(id=1, date=datetime.now(timezone.utc), reply_markup=markup)
    client.get_messages.return_value = [message]
    for module in (mini_apps, messages, runtime):
        monkeypatch.setattr(module, "get_client", lambda account=None: client, raising=False)
        monkeypatch.setattr(module, "ensure_connected", AsyncMock(), raising=False)
    return client


async def _open(source="main", chat_id=BOT_ID, **kwargs):
    arguments = {**SOURCES.get(source, {}), **kwargs}
    return await mini_apps.open_mini_app(
        chat_id=chat_id, source=source, account="sample", **arguments
    )


def _sent(client, kinds=OPENING):
    return [c.args[0] for c in client.await_args_list if isinstance(c.args[0], kinds)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, source, expected",
    [
        ("main", "main", functions.messages.RequestMainWebViewRequest),
        ("app", "app", functions.messages.RequestAppWebViewRequest),
        ("menu", "menu", functions.messages.RequestWebViewRequest),
        ("inline", "button", functions.messages.RequestWebViewRequest),
        ("keyboard", "button", functions.messages.RequestSimpleWebViewRequest),
    ],
)
async def test_source_uses_the_right_request(case, source, expected, monkeypatch):
    client = _client(monkeypatch, markup=_keyboard() if case == "keyboard" else None)

    extra = {"start_param": "x"} if source in ("main", "app") else {}

    data = json.loads(await _open(source, platform="android", **extra))

    expected_data = {
        "status": "ok",
        "web_app_url": APP_URL,
        "bot_id": BOT_ID,
        "bot_username": "some_bot",
        "account_id": ACCOUNT_ID,
    }
    if case == "app":
        expected_data |= {"write_access_requested": False, "write_access_allowed": False}
    assert data == expected_data
    [request] = _sent(client)
    assert type(request) is expected
    assert request.platform == "android"
    await request.resolve(client, mini_apps.utils)
    assert bytes(request)  # the request serializes, nested InputUser included
    if case == "main":
        assert request.start_param == "x"
    elif case == "app":
        # The app that was looked up is the one that is opened.
        assert request.app == types.InputBotAppID(id=APP_ID, access_hash=9)
        assert request.start_param == "x"
    elif case == "menu":
        assert (request.from_bot_menu, request.url) == (True, MENU_URL)
    else:
        assert request.url == BUTTON_URL
        assert not getattr(request, "from_bot_menu", None)


@pytest.mark.asyncio
async def test_app_details_are_fetched_before_the_app_is_opened(monkeypatch):
    client = _client(monkeypatch)
    await _open("app")
    sent = [c.args[0] for c in client.await_args_list]
    assert [type(request) for request in sent] == [
        functions.messages.GetBotAppRequest,
        functions.messages.RequestAppWebViewRequest,
    ]
    assert isinstance(sent[0].app.bot_id, types.InputUser)
    assert sent[0].app.short_name == "shop"
    assert bytes(sent[0])  # the request serializes, nested InputUser included


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [None, False])
@pytest.mark.parametrize("write", [None, True])
async def test_first_use_needs_confirmation(confirm, write, monkeypatch):
    client = _client(monkeypatch, app=_app(inactive=True))
    refused = await _open("app", confirm_first_use=confirm, allow_write_access=write)
    assert "confirm_first_use" in refused
    assert "Sample Shop" in refused
    assert "send messages" not in refused
    assert _sent(client) == []


@pytest.mark.asyncio
async def test_first_use_refusal_names_the_write_access_request(monkeypatch):
    client = _client(monkeypatch, app=_app(inactive=True, request_write_access=True))
    refused = await _open("app")
    assert "send messages" in refused
    assert "allow_write_access" in refused
    assert _sent(client) == []


@pytest.mark.asyncio
async def test_confirmed_first_use_opens_the_app(monkeypatch):
    client = _client(monkeypatch, app=_app(inactive=True))
    assert json.loads(await _open("app", confirm_first_use=True))["status"] == "ok"
    [request] = _sent(client)
    assert not request.write_allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("inactive", [None, True])
@pytest.mark.parametrize(
    "requested, allow, allowed",
    [
        (True, True, True),
        (True, None, False),
        (True, False, False),
        (None, True, False),
        (None, None, False),
    ],
)
async def test_write_access_is_given_only_when_requested_and_allowed(
    requested, allow, allowed, inactive, monkeypatch
):
    app = _app(inactive=inactive, request_write_access=requested)
    client = _client(monkeypatch, app=app)
    result = await _open("app", confirm_first_use=inactive, allow_write_access=allow)
    data = json.loads(result)
    assert data["write_access_requested"] is bool(requested)
    assert data["write_access_allowed"] is allowed
    [request] = _sent(client)
    assert bool(request.write_allowed) is allowed


@pytest.mark.asyncio
async def test_unknown_app_is_not_opened(monkeypatch):
    client = _client(monkeypatch, app=types.messages.BotApp(app=types.BotAppNotModified()))
    assert "details" in await _open("app")
    assert _sent(client) == []


@pytest.mark.asyncio
async def test_button_by_text_in_a_given_message(monkeypatch):
    client = _client(monkeypatch)
    result = await _open("button", button_index=None, button_text="OPEN", message_id="1")
    assert json.loads(result)["status"] == "ok"
    assert client.get_messages.await_args.kwargs == {"ids": 1}


@pytest.mark.asyncio
async def test_query_id_is_an_exact_string(monkeypatch):
    _client(monkeypatch, query_id=QUERY_ID)
    assert json.loads(await _open())["web_app_query_id"] == "-8765432109876543210"


@pytest.mark.asyncio
@pytest.mark.parametrize("menu", [types.BotMenuButtonDefault(), types.BotMenuButtonCommands()])
async def test_menu_button_missing(menu, monkeypatch):
    client = _client(monkeypatch, menu=menu)
    assert "menu button" in await _open("menu")
    assert _sent(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", sorted(SOURCES))
async def test_target_must_be_a_bot(source, monkeypatch):
    client = _client(monkeypatch, entity=_bot(bot=False))
    assert "not a bot" in await _open(source)
    assert client.await_count == 0


@pytest.mark.asyncio
async def test_username_must_match_the_resolved_bot(monkeypatch):
    client = _client(monkeypatch)
    assert "username" in await _open(chat_id="@other_bot")
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", ["@Some_Bot", "extra_bot", " @some_bot "])
async def test_username_match_ignores_case_and_covers_extra_usernames(chat_id, monkeypatch):
    _client(monkeypatch, entity=_bot(usernames=[types.Username(username="Extra_Bot")]))
    assert json.loads(await _open(chat_id=chat_id))["status"] == "ok"


@pytest.mark.asyncio
async def test_callback_button_is_never_pressed(monkeypatch):
    markup = _inline(types.InlineButtonTypeCallback(data=b"ok"))
    client = _client(monkeypatch, markup=markup)
    assert "does not open a mini app" in await _open("button")
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, named",
    [
        ({"source": "app", "app": None}, "app"),
        ({"source": "button", "button_index": None}, "button_text or button_index"),
        ({"source": "button", "button_index": "first"}, "button_index"),
        ({"source": "button", "message_id": "last"}, "message_id"),
        ({"source": "button", "button_index": 3}, "out of range"),
        ({"source": "link"}, "source"),
        ({"source": "main", "app": "shop"}, "app does not apply"),
        ({"source": "menu", "start_param": "x"}, "start_param does not apply"),
        ({"source": "button", "start_param": "x"}, "start_param does not apply"),
        ({"source": "app", "message_id": 1}, "message_id does not apply"),
        ({"source": "main", "button_text": "Open"}, "button_text does not apply"),
        ({"source": "main", "confirm_first_use": True}, "confirm_first_use does not apply"),
        ({"source": "menu", "allow_write_access": True}, "allow_write_access does not apply"),
        ({"source": "menu", "button_index": 0}, "button_index does not apply"),
        ({"source": "button", "button_text": "Open"}, "not both"),
    ],
)
async def test_bad_arguments(arguments, named, monkeypatch):
    client = _client(monkeypatch)
    assert named in await _open(**arguments)
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["999", f"{BOT_ID}:7"])
@pytest.mark.parametrize("source", sorted(SOURCES))
async def test_chat_allowlist_refuses_every_source(source, allowed, monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    assert "TELEGRAM_ALLOWED_CHAT_IDS" in await _open(source)
    assert client.await_count == 0
    client.get_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_lookup_fails_before_the_app_is_opened(monkeypatch):
    client = _client(monkeypatch)
    client.get_me.side_effect = RuntimeError("no account")
    assert "error" in (await _open()).lower()
    assert client.await_count == 0


@pytest.mark.asyncio
async def test_signed_url_is_never_logged(monkeypatch, caplog):
    client = _client(monkeypatch)
    caplog.set_level(logging.DEBUG)
    runtime.logger.addHandler(caplog.handler)
    try:
        await _open()
        client.side_effect = RuntimeError(APP_URL)
        refused = await _open()
    finally:
        runtime.logger.removeHandler(caplog.handler)
    assert "signed-secret" not in refused + caplog.text
    assert "failed" in caplog.text


def _saved_aliases(monkeypatch, tmp_path, *names):
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({name: BOT_ID for name in names}), encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_ALIASES_FILE", str(path))


def _titled(client, title):
    client.get_dialogs.return_value = [SimpleNamespace(name=title, entity=_bot())]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", ["@Dev_News", "Dev_News"])
async def test_unresolved_username_does_not_fall_back_to_a_title(chat_id, monkeypatch, tmp_path):
    _saved_aliases(monkeypatch, tmp_path)
    client = _client(monkeypatch)
    _titled(client, chat_id)
    client.session = None  # no cached peer: the username itself has to resolve

    async def get_entity(target):
        if isinstance(target, str):
            raise errors.UsernameInvalidError(request=None)
        return _bot()

    client.get_entity.side_effect = get_entity
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", str(BOT_ID))
    assert "username" in await _open(chat_id=chat_id)
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [None, str(BOT_ID)])
@pytest.mark.parametrize(
    "chat_id, saved, title",
    [
        ("@pic", [], "@pic"),
        ("@pic", ["pic"], "Other"),
        ("pic", [], "pic"),
    ],
)
async def test_short_username_opens_no_other_bot(
    chat_id, saved, title, allowed, monkeypatch, tmp_path
):
    _saved_aliases(monkeypatch, tmp_path, *saved)
    client = _client(monkeypatch)
    _titled(client, title)
    if allowed:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    assert "username" in await _open(chat_id=chat_id)
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["my wallet", "pic"])
async def test_saved_alias_is_accepted(alias, monkeypatch, tmp_path):
    _saved_aliases(monkeypatch, tmp_path, alias)
    _client(monkeypatch)
    assert json.loads(await _open(chat_id=alias))["status"] == "ok"


@pytest.mark.asyncio
async def test_saved_alias_shaped_like_a_username_is_read_as_one(monkeypatch, tmp_path):
    # apply_alias never applies such an alias, so the text is a username lookup.
    _saved_aliases(monkeypatch, tmp_path, "mywallet")
    client = _client(monkeypatch)
    assert "username" in await _open(chat_id="mywallet")
    assert client.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id, rule", [(BOT_ID, str(BOT_ID)), ("some_bot", str(BOT_ID))])
@pytest.mark.parametrize("source", sorted(SOURCES))
async def test_blocked_bot_is_never_opened(source, chat_id, rule, monkeypatch):
    client = _client(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BLOCKED_CHAT_IDS", rule)
    assert "TELEGRAM_BLOCKED_CHAT_IDS" in await _open(source, chat_id=chat_id)
    assert _sent(client) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [None, str(BOT_ID)])
@pytest.mark.parametrize(
    "link",
    [
        "t.me/wallet",
        "https://t.me/wallet",
        "telegram.me/wallet",
        "tg://resolve?domain=wallet",
        "wallet.t.me",
        " Wallet.T.ME ",
    ],
)
async def test_a_link_never_matches_a_title(link, allowed, monkeypatch, tmp_path):
    _saved_aliases(monkeypatch, tmp_path)
    client = _client(monkeypatch)
    _titled(client, link)
    if allowed:
        monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", allowed)
    assert "instead of a link" in await _open(chat_id=link)
    assert client.await_count == 0
