import asyncio
import io
import sys
from datetime import datetime, timedelta, timezone

import pytest

import session_string_generator


class _NS:
    def __init__(self, expires):
        self.expires = expires


class _FakeQR:
    def __init__(self, wait_outcomes):
        # Each entry is either an exception to raise on wait(), or None to succeed.
        self._wait_outcomes = list(wait_outcomes)
        self.url = "tg://login?token=fake"
        self.expires = datetime.now(timezone.utc) + timedelta(seconds=30)
        self.recreate_calls = 0

    def wait(self, timeout=None):
        return ("wait", self._wait_outcomes.pop(0))

    def recreate(self):
        self.recreate_calls += 1
        self.expires = datetime.now(timezone.utc) + timedelta(seconds=30)
        return ("recreate", None)


class _FakeLoop:
    def run_until_complete(self, marker):
        kind, outcome = marker
        if kind == "wait" and outcome is not None:
            raise outcome
        return None


class _FakeClient:
    def __init__(self, qr):
        self._qr = qr
        self.loop = _FakeLoop()
        self.disconnected = False
        self.sign_in_calls = []

    def qr_login(self):
        return self._qr

    def sign_in(self, password=None):
        self.sign_in_calls.append(password)

    def disconnect(self):
        self.disconnected = True


def test_seconds_until_expiry_handles_naive_and_aware():
    naive = datetime(2999, 1, 1)
    aware = datetime.now(timezone.utc) + timedelta(seconds=30)

    assert session_string_generator._seconds_until_expiry(_NS(naive)) > 1.0
    assert session_string_generator._seconds_until_expiry(_NS(aware)) > 1.0


def test_seconds_until_expiry_never_below_one():
    past = datetime.now(timezone.utc) - timedelta(seconds=10)

    assert session_string_generator._seconds_until_expiry(_NS(past)) == 1.0


def test_qr_login_returns_on_first_successful_scan():
    qr = _FakeQR([None])
    client = _FakeClient(qr)

    session_string_generator._qr_login(client)

    assert qr.recreate_calls == 0
    assert client.disconnected is False


def test_qr_login_refreshes_after_expiry_then_succeeds():
    qr = _FakeQR([asyncio.TimeoutError(), None])
    client = _FakeClient(qr)

    session_string_generator._qr_login(client)

    assert qr.recreate_calls == 1
    assert client.disconnected is False


def test_qr_login_gives_up_after_max_refreshes(monkeypatch):
    monkeypatch.setattr(session_string_generator, "_QR_MAX_REFRESHES", 3)
    qr = _FakeQR([asyncio.TimeoutError()] * 3)
    client = _FakeClient(qr)

    with pytest.raises(SystemExit):
        session_string_generator._qr_login(client)

    assert qr.recreate_calls == 3
    assert client.disconnected is True


def test_qr_login_uses_hidden_password_prompt_for_2fa(monkeypatch):
    qr = _FakeQR([session_string_generator.errors.SessionPasswordNeededError(request=None)])
    client = _FakeClient(qr)
    prompted = []

    monkeypatch.setattr("getpass.getpass", lambda prompt: prompted.append(prompt) or "secret")

    session_string_generator._qr_login(client)

    assert prompted == ["\nTwo-factor authentication enabled. Please enter your password: "]
    assert client.sign_in_calls == ["secret"]


def test_qr_login_retries_2fa_on_invalid_password(monkeypatch):
    qr = _FakeQR([session_string_generator.errors.SessionPasswordNeededError(request=None)])
    client = _FakeClient(qr)
    attempts = []

    def sign_in(password=None):
        attempts.append(password)
        if len(attempts) == 1:
            raise session_string_generator.errors.PasswordHashInvalidError(request=None)

    client.sign_in = sign_in
    entered = iter(["wrong", "right"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(entered))

    session_string_generator._qr_login(client)

    assert attempts == ["wrong", "right"]


class _SentCode:
    phone_code_hash = "sent-code-hash"
    type = type("SentCodeTypeApp", (), {})()


class _PhoneClient:
    def __init__(self, *, authorized_after_code=False, code_errors=(), password_errors=()):
        self.authorized_after_code = authorized_after_code
        self.code_errors = list(code_errors)
        self.password_errors = list(password_errors)
        self.phone = None
        self.code_calls = []
        self.passwords = []
        self.disconnected = False
        self._authorized = False

    def send_code_request(self, phone):
        self.phone = phone
        return _SentCode()

    def sign_in(self, *args, **kwargs):
        if "code" in kwargs:
            self.code_calls.append(kwargs)
            if self.code_errors:
                raise self.code_errors.pop(0)
            self._authorized = self.authorized_after_code
            return None

        password = kwargs["password"]
        self.passwords.append(password)
        if self.password_errors:
            raise self.password_errors.pop(0)
        self._authorized = True
        return None

    def get_me(self):
        return object() if self._authorized else None

    def disconnect(self):
        self.disconnected = True


def _patch_phone_input(monkeypatch, code="12345"):
    entered = iter(["+10000000000", code])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(entered))


def test_code_delivery_hint_tells_user_to_check_telegram_app():
    assert "Telegram app" in session_string_generator._code_delivery_hint(_SentCode())


def test_phone_login_uses_returned_code_hash_and_skips_2fa_when_authorized(monkeypatch):
    client = _PhoneClient(authorized_after_code=True)
    prompted = []

    _patch_phone_input(monkeypatch)
    monkeypatch.setattr("getpass.getpass", lambda prompt: prompted.append(prompt) or "secret")

    session_string_generator._phone_login(client)

    assert client.phone == "+10000000000"
    assert client.code_calls == [
        {
            "phone": "+10000000000",
            "code": "12345",
            "phone_code_hash": "sent-code-hash",
        }
    ]
    assert prompted == []
    assert client.passwords == []


def test_phone_login_prompts_2fa_when_code_did_not_authorize_session(monkeypatch):
    # Telethon may return without raising even though Telegram is still
    # waiting for the cloud password; the server round-trip must catch that.
    client = _PhoneClient(authorized_after_code=False)
    prompted = []

    _patch_phone_input(monkeypatch)
    monkeypatch.setattr("getpass.getpass", lambda prompt: prompted.append(prompt) or "secret")

    session_string_generator._phone_login(client)

    assert prompted == ["2FA password: "]
    assert client.passwords == ["secret"]


def test_phone_login_prompts_2fa_when_sign_in_raises_password_needed(monkeypatch):
    client = _PhoneClient(
        code_errors=[session_string_generator.errors.SessionPasswordNeededError(request=None)]
    )
    prompted = []

    _patch_phone_input(monkeypatch)
    monkeypatch.setattr("getpass.getpass", lambda prompt: prompted.append(prompt) or "secret")

    session_string_generator._phone_login(client)

    assert prompted == ["2FA password: "]
    assert client.passwords == ["secret"]


def test_phone_login_does_not_resubmit_an_empty_code(monkeypatch, capsys):
    client = _PhoneClient(authorized_after_code=True)
    entered = iter(["+10000000000", "", "12345"])

    monkeypatch.setattr("builtins.input", lambda _prompt="": next(entered))

    session_string_generator._phone_login(client)

    assert [call["code"] for call in client.code_calls] == ["12345"]
    assert "nothing was submitted" in capsys.readouterr().out


def test_phone_login_retries_a_rejected_code(monkeypatch, capsys):
    client = _PhoneClient(
        authorized_after_code=True,
        code_errors=[session_string_generator.errors.PhoneCodeInvalidError(request=None)],
    )
    entered = iter(["+10000000000", "00000", "12345"])

    monkeypatch.setattr("builtins.input", lambda _prompt="": next(entered))

    session_string_generator._phone_login(client)

    assert [call["code"] for call in client.code_calls] == ["00000", "12345"]
    assert "Telegram rejected that code" in capsys.readouterr().out


def test_phone_login_retries_invalid_2fa_password(monkeypatch):
    client = _PhoneClient(
        password_errors=[session_string_generator.errors.PasswordHashInvalidError(request=None)]
    )
    entered = iter(["+10000000000", "12345"])
    passwords = iter(["wrong", "right"])

    monkeypatch.setattr("builtins.input", lambda _prompt="": next(entered))
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(passwords))

    session_string_generator._phone_login(client)

    assert client.passwords == ["wrong", "right"]


def test_phone_login_exits_cleanly_when_code_expired(monkeypatch):
    client = _PhoneClient(
        code_errors=[session_string_generator.errors.PhoneCodeExpiredError(request=None)]
    )

    _patch_phone_input(monkeypatch)

    with pytest.raises(SystemExit):
        session_string_generator._phone_login(client)

    assert client.disconnected is True


def test_phone_login_gives_up_after_three_invalid_codes(monkeypatch):
    client = _PhoneClient(
        code_errors=[
            session_string_generator.errors.PhoneCodeInvalidError(request=None),
            session_string_generator.errors.PhoneCodeInvalidError(request=None),
            session_string_generator.errors.PhoneCodeInvalidError(request=None),
        ]
    )
    entered = iter(["+10000000000", "00000", "00001", "00002"])

    monkeypatch.setattr("builtins.input", lambda _prompt="": next(entered))

    with pytest.raises(SystemExit):
        session_string_generator._phone_login(client)

    assert client.disconnected is True
    assert [call["code"] for call in client.code_calls] == ["00000", "00001", "00002"]


class _BotClient(_PhoneClient):
    def __init__(self, error=None):
        super().__init__()
        self.error = error
        self.bot_tokens = []

    def sign_in(self, *, bot_token):
        self.bot_tokens.append(bot_token)
        if self.error:
            raise self.error
        self._authorized = True


def _no_visible_input(prompt=""):
    pytest.fail(f"visible input used for {prompt!r}")


def test_bot_login_asks_for_the_token_with_hidden_input(monkeypatch, capsys):
    client = _BotClient()
    prompted = []
    monkeypatch.setattr("builtins.input", _no_visible_input)
    monkeypatch.setattr(
        "getpass.getpass", lambda prompt: prompted.append(prompt) or " 123456:ABC-DEF "
    )

    session_string_generator._bot_login(client)

    captured = capsys.readouterr()
    assert prompted == ["Bot token: "]
    assert client.bot_tokens == ["123456:ABC-DEF"]
    assert client.phone is None  # no login code was requested
    assert "ABC-DEF" not in captured.out + captured.err


def test_bot_login_asks_again_when_the_token_is_empty(monkeypatch, capsys):
    client = _BotClient()
    entered = iter(["", "  ", "123456:ABC-DEF"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(entered))

    session_string_generator._bot_login(client)

    assert client.bot_tokens == ["123456:ABC-DEF"]
    assert capsys.readouterr().out.count("cannot be empty") == 2


def test_bot_login_hides_the_token_when_sign_in_fails(monkeypatch, capsys):
    client = _BotClient(error=ValueError("bad token 123456:ABC-DEF"))
    monkeypatch.setattr("getpass.getpass", lambda prompt: "123456:ABC-DEF")

    with pytest.raises(SystemExit):
        session_string_generator._bot_login(client)

    captured = capsys.readouterr()
    assert "Bot sign-in failed: ValueError" in captured.out
    assert "ABC-DEF" not in captured.out + captured.err
    assert client.disconnected is True


def test_phone_login_does_not_send_a_bot_token_as_a_phone_number(monkeypatch, capsys):
    client = _BotClient()
    prompted = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt="": prompted.append(prompt) or "123456:ABC-DEF"
    )

    with pytest.raises(SystemExit):
        session_string_generator._phone_login(client)

    captured = capsys.readouterr()
    assert prompted == ["Please enter your phone: "]
    assert client.phone is None
    assert client.bot_tokens == []
    assert "--bot" in captured.out
    assert "ABC-DEF" not in captured.out + captured.err
    assert client.disconnected is True


def _bytes_stdout(encoding):
    """A strict TextIOWrapper standing in for a redirected console stream."""
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", write_through=True)


def test_render_qr_prints_ascii_art_when_console_can_encode(monkeypatch):
    qr = _FakeQR([])
    stdout = _bytes_stdout("utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)

    session_string_generator._render_qr(qr)

    out = stdout.buffer.getvalue().decode("utf-8")
    assert "▄" in out  # the half-block characters of the QR art
    assert qr.url in out


def test_render_qr_falls_back_to_link_when_console_cannot_encode(monkeypatch):
    # Redirected stdout on Windows uses the ANSI code page (cp1252), which
    # cannot encode the QR block characters and used to crash the generator.
    qr = _FakeQR([])
    stdout = _bytes_stdout("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)

    session_string_generator._render_qr(qr)

    out = stdout.buffer.getvalue().decode("cp1252")
    assert "cannot draw the QR code" in out
    assert qr.url in out
    assert "Waiting for you to scan..." in out


def test_harden_stdio_replaces_unencodable_output_instead_of_crashing(monkeypatch):
    stdout = _bytes_stdout("cp1252")
    stderr = _bytes_stdout("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    session_string_generator._harden_stdio()
    print("session for █Ж█ ready")  # raises under strict cp1252

    out = stdout.buffer.getvalue().decode("cp1252")
    assert "session for" in out
    assert "ready" in out


def test_parse_args_qr_selects_qr_login(monkeypatch):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr"])

    args = session_string_generator._parse_args()

    assert args.qr is True
    assert args.phone is False


def test_parse_args_phone_selects_phone_login(monkeypatch):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--phone"])

    args = session_string_generator._parse_args()

    assert args.qr is False
    assert args.phone is True


def test_parse_args_bot_selects_bot_login(monkeypatch):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--bot"])

    args = session_string_generator._parse_args()

    assert args.bot is True
    assert args.qr is False
    assert args.phone is False


def test_parse_args_without_flags_keeps_interactive_login_choice(monkeypatch):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py"])

    args = session_string_generator._parse_args()

    assert args.qr is False
    assert args.phone is False


def test_parse_args_rejects_conflicting_login_modes(monkeypatch):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr", "--phone"])

    with pytest.raises(SystemExit):
        session_string_generator._parse_args()


class _AuthorizedClient:
    def __init__(self, *args, **kwargs):
        self.session = object()
        self.disconnected = False

    def connect(self):
        pass

    def is_user_authorized(self):
        return True

    def get_me(self):
        return object()

    def disconnect(self):
        self.disconnected = True


class _FakeStringSession:
    def __init__(self, *args):
        pass

    @staticmethod
    def save(session):
        return "NEWSESSION"


class _UnauthorizedClient(_AuthorizedClient):
    def is_user_authorized(self):
        return False

    def get_me(self):
        return None


@pytest.mark.parametrize(
    ("argv", "choice", "expected"),
    [
        (["--bot"], None, "bot"),
        ([], "3", "bot"),
        ([], "2", "phone"),
        ([], "1", "qr"),
        ([], "", "qr"),
    ],
)
def test_main_selects_the_login_method_before_asking_for_credentials(
    monkeypatch, argv, choice, expected
):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", *argv])
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    monkeypatch.setattr(session_string_generator, "_harden_stdio", lambda: None)
    monkeypatch.setattr(session_string_generator, "_check_installation", lambda: None)
    monkeypatch.setattr(session_string_generator, "client_identity_kwargs", dict)
    monkeypatch.setattr(session_string_generator, "TelegramClient", _UnauthorizedClient)
    monkeypatch.setattr(session_string_generator, "StringSession", _FakeStringSession)
    answers = iter([""] if choice is None else ["", choice])  # account label, login method
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    used = []
    for name in ("qr", "phone", "bot"):
        login = f"_{name}_login"
        monkeypatch.setattr(
            session_string_generator, login, lambda _client, name=name: used.append(name)
        )

    # The fake client never becomes authorized, so main() stops after the login step.
    with pytest.raises(SystemExit):
        session_string_generator.main()

    assert used == [expected]


def test_main_refuses_to_save_session_when_login_did_not_authorize(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr"])
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    monkeypatch.setattr(session_string_generator, "_harden_stdio", lambda: None)
    monkeypatch.setattr(session_string_generator, "_check_installation", lambda: None)
    monkeypatch.setattr(session_string_generator, "client_identity_kwargs", dict)
    monkeypatch.setattr(session_string_generator, "TelegramClient", _UnauthorizedClient)
    monkeypatch.setattr(session_string_generator, "StringSession", _FakeStringSession)
    monkeypatch.setattr(session_string_generator, "_qr_login", lambda client: None)
    answers = iter(["", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    with pytest.raises(SystemExit):
        session_string_generator.main()

    out = capsys.readouterr().out
    assert "Telegram did not authorize the session" in out
    assert "NEWSESSION" not in out


def test_env_update_keeps_utf8_file_under_windows_locale(monkeypatch, tmp_path):
    # .env is UTF-8 (python-dotenv reads it that way); the update must not fall
    # back to the locale encoding, here cp1252 as on an English Windows install.
    real_open = open

    def locale_open(file, mode="r", *args, encoding=None, **kwargs):
        if "b" not in mode and encoding is None:
            encoding = "cp1252"
        return real_open(file, mode, *args, encoding=encoding, **kwargs)

    env_file = tmp_path / ".env"
    original = "# Настройки Telegram\nTELEGRAM_API_ID=1\n"
    env_file.write_text(original, encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(session_string_generator, "open", locale_open, raising=False)
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr"])
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    monkeypatch.setattr(session_string_generator, "_harden_stdio", lambda: None)
    monkeypatch.setattr(session_string_generator, "_check_installation", lambda: None)
    monkeypatch.setattr(session_string_generator, "client_identity_kwargs", dict)
    monkeypatch.setattr(session_string_generator, "TelegramClient", _AuthorizedClient)
    monkeypatch.setattr(session_string_generator, "StringSession", _FakeStringSession)
    answers = iter(["", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    session_string_generator.main()

    assert env_file.read_text(encoding="utf-8") == (
        original + "TELEGRAM_SESSION_STRING=NEWSESSION\n"
    )


def test_env_update_starts_a_new_line_after_an_unterminated_last_line(monkeypatch, tmp_path):
    # Without the line break the session string would be glued to the API hash.
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=hash", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr"])
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    monkeypatch.setattr(session_string_generator, "_harden_stdio", lambda: None)
    monkeypatch.setattr(session_string_generator, "_check_installation", lambda: None)
    monkeypatch.setattr(session_string_generator, "client_identity_kwargs", dict)
    monkeypatch.setattr(session_string_generator, "TelegramClient", _AuthorizedClient)
    monkeypatch.setattr(session_string_generator, "StringSession", _FakeStringSession)
    answers = iter(["", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    session_string_generator.main()

    assert env_file.read_text(encoding="utf-8") == (
        "TELEGRAM_API_ID=1\nTELEGRAM_API_HASH=hash\nTELEGRAM_SESSION_STRING=NEWSESSION\n"
    )


def test_dash_account_label_suggests_shell_safe_env_var(monkeypatch, capsys):
    # The suggested variable must be the one the migrator and the server read:
    # `export TELEGRAM_SESSION_STRING_MY-WORK=...` is not valid shell syntax.
    monkeypatch.setattr("sys.argv", ["session_string_generator.py", "--qr"])
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "hash")
    monkeypatch.setattr(session_string_generator, "_harden_stdio", lambda: None)
    monkeypatch.setattr(session_string_generator, "_check_installation", lambda: None)
    monkeypatch.setattr(session_string_generator, "client_identity_kwargs", dict)
    monkeypatch.setattr(session_string_generator, "TelegramClient", _AuthorizedClient)
    monkeypatch.setattr(session_string_generator, "StringSession", _FakeStringSession)
    answers = iter(["my-work", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    session_string_generator.main()

    out = capsys.readouterr().out
    assert "TELEGRAM_SESSION_STRING_MY_WORK=NEWSESSION" in out
    assert "MY-WORK" not in out
