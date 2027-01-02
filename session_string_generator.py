#!/usr/bin/env python3
"""
Telegram Session String Generator

This script generates a session string that can be used for Telegram authentication
with the Telegram MCP server. The session string allows for portable authentication
without storing session files.

Usage:
    python session_string_generator.py
    python session_string_generator.py --qr
    python session_string_generator.py --bot

Requirements:
    - telethon
    - python-dotenv

Note on ID Formats:
When using the MCP server, please be aware that all `chat_id` and `user_id`
parameters support integer IDs, string representations of IDs (e.g., "123456"),
and usernames (e.g., "@mychannel").
"""

import argparse
import asyncio
import getpass
import io
import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from telethon import errors
from telethon.sessions import StringSession
from telethon.sync import TelegramClient
from telegram_mcp.account_labels import canonical_account_label
from telegram_mcp.client_identity import client_identity_kwargs
from telegram_mcp.install_guard import UnsafeInstallationError, assert_safe_distribution

# How many times the QR code is regenerated after expiry before giving up.
_QR_MAX_REFRESHES = 10

load_dotenv()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a Telegram session string for telegram-mcp."
    )
    login_group = parser.add_mutually_exclusive_group()
    login_group.add_argument(
        "--qr",
        action="store_true",
        help="Use Telegram QR login without prompting for a login method.",
    )
    login_group.add_argument(
        "--phone",
        action="store_true",
        help="Use phone number + verification code login without prompting for a login method.",
    )
    login_group.add_argument(
        "--bot",
        action="store_true",
        help="Use bot token login without prompting for a login method.",
    )
    return parser.parse_args()


def _check_installation() -> None:
    try:
        assert_safe_distribution()
    except UnsafeInstallationError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


def _stream_can_encode(text: str, stream) -> bool:
    """True if *stream* can write *text* without raising UnicodeEncodeError."""
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return True
    try:
        text.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def _harden_stdio() -> None:
    """Replace unencodable output instead of crashing mid-login.

    On Windows, redirected stdout falls back to the legacy ANSI code page
    (e.g. cp1252), which cannot encode the QR block characters or non-latin
    text, so a bare print() raises UnicodeEncodeError and aborts the login.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _render_qr(qr) -> None:
    import qrcode

    print("\n----- QR Code Login -----\n")

    qr_obj = qrcode.QRCode(border=1)
    qr_obj.add_data(qr.url)
    qr_obj.make(fit=True)
    f = io.StringIO()
    qr_obj.print_ascii(out=f, invert=True)
    art = f.getvalue()

    if _stream_can_encode(art, sys.stdout):
        print(art)
        print("Scan the QR code above with your Telegram app:")
        print("  Open Telegram > Settings > Devices > Link Desktop Device\n")
        print(f"Or open this link on a device where you're logged in:\n  {qr.url}\n")
    else:
        encoding = getattr(sys.stdout, "encoding", None) or "unknown"
        print(f"This console ({encoding}) cannot draw the QR code.")
        print(f"Open this link on a device where you're logged in instead:\n  {qr.url}\n")

    print(f"Expires at: {qr.expires.strftime('%H:%M:%S')}")
    print("Waiting for you to scan...")


def _seconds_until_expiry(qr) -> float:
    """Seconds left before this QR token expires, with a small safety margin."""
    expires = qr.expires
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    remaining = (expires - datetime.now(timezone.utc)).total_seconds()
    return max(1.0, remaining - 1.0)


def _qr_login(client: TelegramClient) -> None:
    qr = client.qr_login()
    _render_qr(qr)

    for _ in range(_QR_MAX_REFRESHES):
        try:
            client.loop.run_until_complete(qr.wait(timeout=_seconds_until_expiry(qr)))
            return
        except asyncio.TimeoutError:
            client.loop.run_until_complete(qr.recreate())
            print("\nQR code expired, here is a fresh one.")
            _render_qr(qr)
        except errors.SessionPasswordNeededError:
            while True:
                pw = getpass.getpass(
                    "\nTwo-factor authentication enabled. Please enter your password: "
                )
                try:
                    client.sign_in(password=pw)
                    return
                except errors.PasswordHashInvalidError:
                    print("Invalid password, please try again.")

    print("\nQR code expired too many times. Please run the generator again.")
    client.disconnect()
    sys.exit(1)


_CODE_DELIVERY_HINTS = {
    "SentCodeTypeApp": "inside the Telegram app (chat with 'Telegram')",
    "SentCodeTypeSms": "by SMS",
    "SentCodeTypeCall": "by phone call",
    "SentCodeTypeFlashCall": "by flash call",
    "SentCodeTypeMissedCall": "by missed call",
    "SentCodeTypeEmailCode": "by email",
    "SentCodeTypeFragmentSms": "by SMS (Fragment)",
}


def _code_delivery_hint(sent) -> str:
    name = type(getattr(sent, "type", None)).__name__
    return _CODE_DELIVERY_HINTS.get(name, "by Telegram")


def _phone_login(client: TelegramClient) -> None:
    phone = input("Please enter your phone: ")

    if ":" in phone:
        # Only a bot token contains a colon. Do not send it as a phone number.
        print("\nThis looks like a bot token. Run the generator again and choose")
        print("bot token login (--bot), which hides what you type.")
        client.disconnect()
        sys.exit(1)

    try:
        sent = client.send_code_request(phone)
    except errors.FloodWaitError as e:
        print(f"\nFlood wait error; you must wait {e.seconds} seconds before trying again.")
        client.disconnect()
        sys.exit(1)
    except errors.PhoneNumberInvalidError:
        print("\nThe phone number is invalid.")
        client.disconnect()
        sys.exit(1)
    except Exception as e:
        print(f"\nError sending code: {e}")
        client.disconnect()
        sys.exit(1)

    print(f"\nTelegram sent the login code {_code_delivery_hint(sent)}.")
    print("Enter only the newest code; older codes stop working after a new request.")

    for _ in range(3):
        code = input("\nPlease enter the code you received: ").strip()
        if not code:
            print("No code entered, nothing was submitted. Try again.")
            continue
        try:
            client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            break
        except errors.SessionPasswordNeededError:
            # Telegram accepted the code and is waiting for the cloud password.
            break
        except errors.PhoneCodeInvalidError:
            print("Telegram rejected that code. Check the newest message and try again.")
        except errors.PhoneCodeExpiredError:
            print("\nThe code has expired. Run the generator again.")
            client.disconnect()
            sys.exit(1)
    else:
        print("\nToo many invalid codes. Run the generator again.")
        client.disconnect()
        sys.exit(1)

    # get_me() performs a server round-trip, so a session that is still waiting
    # for 2FA is not mistaken for a completed login.
    if client.get_me() is not None:
        return

    print("\n" + "=" * 60)
    print("2FA REQUIRED: Telegram accepted the code and now needs your")
    print("cloud password (Settings -> Privacy and Security -> Two-Step Verification).")
    print("Type it and press Enter. Input is hidden; this is normal.")
    print("=" * 60)
    while True:
        pw = getpass.getpass("2FA password: ")
        if not pw:
            print("Password cannot be empty. Try again.")
            continue
        try:
            client.sign_in(password=pw)
        except errors.PasswordHashInvalidError:
            print("Password not accepted. Try again.")
            continue
        except errors.SessionPasswordNeededError:
            continue
        if client.get_me() is not None:
            return
        print("Password not accepted. Try again.")


def _bot_login(client: TelegramClient) -> None:
    print("\nPaste the bot token from @BotFather and press Enter.")
    print("Input is hidden; this is normal.")
    token = ""
    while not token:
        token = getpass.getpass("Bot token: ").strip()
        if not token:
            print("Bot token cannot be empty. Try again.")

    try:
        client.sign_in(bot_token=token)
    except Exception as e:
        # The error text could repeat the token, so name only the error type.
        print(f"\nBot sign-in failed: {type(e).__name__}")
        client.disconnect()
        sys.exit(1)


def main() -> None:
    _harden_stdio()
    args = _parse_args()
    _check_installation()

    API_ID = os.getenv("TELEGRAM_API_ID")
    API_HASH = os.getenv("TELEGRAM_API_HASH")

    if not API_ID or not API_HASH:
        print("Error: TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env file")
        print("Create an .env file with your credentials from https://my.telegram.org/apps")
        sys.exit(1)

    try:
        API_ID = int(API_ID)
    except ValueError:
        print("Error: TELEGRAM_API_ID must be an integer")
        sys.exit(1)

    print("\n----- Telegram Session String Generator -----\n")
    print("This script will generate a session string for your Telegram account.")
    print("The generated session string can be added to your .env file.")
    print(
        "\nYour credentials will NOT be stored on any server and are only "
        "used for local authentication.\n"
    )

    try:
        label = (
            input("Account label (optional, e.g. 'work', 'personal'; leave empty for default): ")
            .strip()
            .lower()
        )
    except EOFError:
        # Non-interactive stdin (piped/scripted runs): fall back to the default label.
        label = ""
    # The suggested env var must match what the migrator and the server read:
    # `export TELEGRAM_SESSION_STRING_MY-WORK=...` is not valid shell syntax.
    label = canonical_account_label(label)

    if args.qr:
        method = "1"
    elif args.phone:
        method = "2"
    elif args.bot:
        method = "3"
    else:
        print("\nChoose login method:")
        print("  1) QR code login (recommended -- scan from your Telegram app)")
        print("  2) Phone number + verification code")
        print("  3) Bot token")
        method = input("\nEnter 1, 2 or 3 [default: 1]: ").strip() or "1"

    try:
        client = TelegramClient(StringSession(), API_ID, API_HASH, **client_identity_kwargs())
        client.connect()

        if not client.is_user_authorized():
            if method == "1":
                _qr_login(client)
            elif method == "3":
                _bot_login(client)
            else:
                _phone_login(client)

        if client.get_me() is None:
            print("\nError: Telegram did not authorize the session.")
            print("No session string was saved. Run the generator again.")
            client.disconnect()
            sys.exit(1)

        session_string = StringSession.save(client.session)

        if label:
            env_var = f"TELEGRAM_SESSION_STRING_{label.upper()}"
        else:
            env_var = "TELEGRAM_SESSION_STRING"

        print("\nAuthentication successful!")
        print("\n----- Your Session String -----")
        print(f"\n{session_string}\n")
        print("Add this to your .env file as:")
        print(f"{env_var}={session_string}")
        print("\nIMPORTANT: Keep this string private and never share it with anyone!")

        try:
            choice = input(
                "\nWould you like to automatically update your .env file "
                "with this session string? (y/N): "
            )
        except EOFError:
            choice = "n"
        if choice.lower() == "y":
            try:
                # python-dotenv reads .env as UTF-8; the locale default
                # (cp1252, cp1251, cp936 on Windows) can't decode it.
                with open(".env", "r", encoding="utf-8") as file:
                    env_contents = file.readlines()

                session_string_line_found = False
                for i, line in enumerate(env_contents):
                    if line.startswith(f"{env_var}="):
                        env_contents[i] = f"{env_var}={session_string}\n"
                        session_string_line_found = True
                        break

                if not session_string_line_found:
                    if env_contents and not env_contents[-1].endswith("\n"):
                        env_contents[-1] += "\n"
                    env_contents.append(f"{env_var}={session_string}\n")

                with open(".env", "w", encoding="utf-8") as file:
                    file.writelines(env_contents)

                print("\n.env file updated successfully!")
            except Exception as e:
                print(f"\nError updating .env file: {e}")
                print("Please manually add the session string to your .env file.")

        client.disconnect()

    except Exception as e:
        print(f"\nError: {e}")
        print("Failed to generate session string. Please try again.")
        sys.exit(1)


if __name__ == "__main__":
    main()
