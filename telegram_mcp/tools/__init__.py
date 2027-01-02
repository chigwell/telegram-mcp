"""Import tool modules so their MCP decorators register with the shared server."""

from telegram_mcp.tools.accounts import *  # noqa: F401
from telegram_mcp.tools.contacts import *  # noqa: F401
from telegram_mcp.tools.chats import *  # noqa: F401
from telegram_mcp.tools.messages import *  # noqa: F401
from telegram_mcp.tools.groups import *  # noqa: F401
from telegram_mcp.tools.media import *  # noqa: F401
from telegram_mcp.tools.profile import *  # noqa: F401
from telegram_mcp.tools.folders import *  # noqa: F401
from telegram_mcp.tools.events import *  # noqa: F401
from telegram_mcp.tools.communities import *  # noqa: F401
from telegram_mcp.tools.custom_emoji import *  # noqa: F401
from telegram_mcp.tools.stickers import *  # noqa: F401
from telegram_mcp.tools.stats import *  # noqa: F401
from telegram_mcp.tools.quick_replies import *  # noqa: F401
from telegram_mcp.tools.stories import *  # noqa: F401
from telegram_mcp.tools.mini_apps import *  # noqa: F401
from telegram_mcp.tools.humanize import *  # noqa: F401
from telegram_mcp.tools import media_stream as _media_stream  # noqa: F401
from telegram_mcp.tools import local_document as _local_document  # noqa: F401

__all__ = [name for name in globals() if not name.startswith("_")]
