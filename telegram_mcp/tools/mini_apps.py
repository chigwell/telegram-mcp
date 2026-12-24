"""Open a bot's Mini App and hand its signed URL to a browser."""

from telegram_mcp.runtime import *
from telegram_mcp.tools.messages import (
    _WEB_APP_KINDS,
    _choose_button,
    _int_or_error,
    _keyboard_message,
)

# The arguments each source takes, besides chat_id, platform and account.
_SOURCE_ARGUMENTS = {
    "main": ("start_param",),
    "menu": (),
    "app": ("app", "start_param", "confirm_first_use", "allow_write_access"),
    "button": ("message_id", "button_text", "button_index"),
}


async def _named_app(cl, bot, short_name):
    """Return (messages.BotApp, error) for a bot's app."""
    # Telethon does not resolve the bot nested in InputBotAppShortName.
    app = types.InputBotAppShortName(utils.get_input_user(bot), short_name)
    info = await cl(functions.messages.GetBotAppRequest(app=app, hash=0))
    if not isinstance(info.app, types.BotApp):
        return None, "Telegram returned no details for this app, so it was not opened."
    return info, None


def _first_use_refusal(title, asks_to_write):
    name = json.dumps(sanitize_name(title), ensure_ascii=False)
    text = (
        f"This account has not used the app {name} yet, so it was not opened. "
        "Ask the user, then call again with confirm_first_use=true."
    )
    if asks_to_write:
        text += (
            " The bot also asks to send messages to the user; "
            "add allow_write_access=true only if they agree."
        )
    return text


@mcp.tool(
    annotations=ToolAnnotations(title="Open Mini App", openWorldHint=True, destructiveHint=True)
)
@with_account(readonly=False, returns_chat_data=True)
@validate_id("chat_id")
@flood_category("send")
async def open_mini_app(
    chat_id: Union[int, str],
    source: str = "main",
    app: Optional[str] = None,
    start_param: Optional[str] = None,
    message_id: Optional[Union[int, str]] = None,
    button_text: Optional[str] = None,
    button_index: Optional[int] = None,
    confirm_first_use: Optional[bool] = None,
    allow_write_access: Optional[bool] = None,
    platform: str = "web",
    account: Optional[str] = None,
) -> str:
    """
    Open a bot's Mini App and return JSON with its signed web_app_url for a browser.

    Keep web_app_url private: it signs the browser in as this account. If
    web_app_query_id is returned, call prolong_web_view with it and bot_id every
    60 seconds while the app is open.

    A named app that this account has not used yet is not opened: the reply says so.
    Ask the user, then call again with confirm_first_use.

    Args:
        chat_id: The bot.
        source: "main" (the bot's main app), "menu" (its menu button), "app" (a
            named app, t.me/BOT/APP) or "button" (a button in the bot chat).
        app: The app's short name, for source "app".
        start_param: Start parameter, for "main" and "app".
        message_id: Message with the button, for "button"; latest if omitted.
        button_text: Exact button text (case-insensitive), for "button".
        button_index: Zero-based button index, for "button"; not with button_text.
        confirm_first_use: Set to true once the user agreed to open an app that is new
            to this account, for "app".
        allow_write_access: Set to true if the user lets the bot send them messages, for
            "app". Applies only if the app asks for it; off by default.
        platform: Client platform reported to the app.
    """
    try:
        if source not in _SOURCE_ARGUMENTS:
            return "source must be main, menu, app or button."
        given = dict(
            app=app,
            start_param=start_param,
            message_id=message_id,
            button_text=button_text,
            button_index=button_index,
            confirm_first_use=confirm_first_use,
            allow_write_access=allow_write_access,
        )
        for name, value in given.items():
            if value is not None and name not in _SOURCE_ARGUMENTS[source]:
                return f"{name} does not apply to source {source}."
        if button_text is not None and button_index is not None:
            return "Provide button_text or button_index, not both."
        if source == "app" and not app:
            return 'Provide app, the short name, for source "app".'
        if source == "button" and not button_text and button_index is None:
            return "Provide button_text or button_index to choose a button."
        message_id, error = _int_or_error(message_id, "message_id")
        if error:
            return error
        button_index, error = _int_or_error(button_index, "button_index")
        if error:
            return error

        # What the caller wrote: validate_id may have replaced it with an id.
        asked = getattr(chat_id, "wording", chat_id)
        if isinstance(asked, str):
            asked = asked.strip()
            # A link is not looked up as a username, so it could match a chat title.
            if "/" in asked or asked.lower().endswith(".t.me"):
                return "Give the bot's username or numeric id instead of a link."

        cl = get_client(account)
        await ensure_connected(cl)
        entity = await resolve_entity(chat_id, cl)
        if not getattr(entity, "bot", False):
            return "The target is not a bot."
        # A username that is not found can resolve to a chat with that title.
        if isinstance(asked, str):
            # Usernames under 5 characters are not "handle-like"; a saved alias may be one.
            short = re.fullmatch(r"[A-Za-z0-9_]{1,4}", asked) and alias_key(asked) not in (
                load_aliases()
            )
            if asked.startswith("@") or is_handle_like(asked) or short:
                names = [entity.username] + [u.username for u in entity.usernames or []]
                if asked.lstrip("@").lower() not in [name.lower() for name in names if name]:
                    return "The bot found does not have that username."

        extra = {}
        if source == "button":
            _, keyboard = await _keyboard_message(cl, entity, message_id, limit=20)
            if not keyboard:
                return "No message with buttons found."
            button, error = _choose_button(keyboard.buttons, button_text, button_index)
            if error:
                return error
            if button.kind not in _WEB_APP_KINDS:
                return f"The selected button ({button.kind}) does not open a mini app."
            url = button.raw.type.url
            if button.kind == "web_app":
                request = functions.messages.RequestSimpleWebViewRequest(
                    bot=entity, platform=platform, url=url
                )
            else:
                request = functions.messages.RequestWebViewRequest(
                    peer=entity, bot=entity, platform=platform, url=url
                )
        elif source == "menu":
            full = await cl(functions.users.GetFullUserRequest(id=entity))
            menu = getattr(full.full_user.bot_info, "menu_button", None)
            if not isinstance(menu, types.BotMenuButton):
                return "This bot's menu button does not open a mini app."
            request = functions.messages.RequestWebViewRequest(
                peer=entity, bot=entity, platform=platform, from_bot_menu=True, url=menu.url
            )
        elif source == "app":
            info, error = await _named_app(cl, entity, app)
            if error:
                return error
            asks_to_write = bool(info.request_write_access)
            if info.inactive and not confirm_first_use:
                return _first_use_refusal(info.app.title, asks_to_write)
            may_write = asks_to_write and bool(allow_write_access)
            extra = {"write_access_requested": asks_to_write, "write_access_allowed": may_write}
            request = functions.messages.RequestAppWebViewRequest(
                peer=entity,
                app=types.InputBotAppID(id=info.app.id, access_hash=info.app.access_hash),
                platform=platform,
                write_allowed=may_write or None,
                start_param=start_param,
            )
        else:
            request = functions.messages.RequestMainWebViewRequest(
                peer=entity, bot=entity, platform=platform, start_param=start_param
            )

        # Looked up first, so that a failure here does not waste a signed URL.
        account_id = (await cl.get_me(input_peer=True)).user_id
        view = await cl(request)
        result = {
            "status": "ok",
            "web_app_url": view.url,
            "bot_id": entity.id,
            "bot_username": entity.username,
            "account_id": account_id,
            **extra,
        }
        if view.query_id is not None:
            # A string keeps the signed 64-bit ID exact in JavaScript clients.
            result["web_app_query_id"] = str(view.query_id)
        return json.dumps(result, ensure_ascii=False)
    except Exception as error:
        return log_and_format_error("open_mini_app", error, chat_id=chat_id, source=source)


__all__ = ["open_mini_app"]
