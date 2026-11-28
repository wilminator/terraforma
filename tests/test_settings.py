"""settings.toml: the example is valid, mistakes are caught, and the migrate command uses it."""

import os
import sqlite3
import traceback
from pathlib import Path

import pytest

from terraforma.__main__ import main
from terraforma.settings import SettingsError, load_settings

pytestmark = pytest.mark.accounts

ROOT = Path(__file__).parent.parent


def write(tmp_path, text: str) -> Path:
    path = tmp_path / "settings.toml"
    path.write_text(text)
    return path


def test_the_example_settings_file_is_valid():
    settings = load_settings(ROOT / "settings.example.toml")
    assert settings.database_url.startswith("postgresql+asyncpg://")
    assert settings.mail is None, "mail is commented out in the example"


def test_a_misspelled_setting_is_an_error_not_ignored(tmp_path):
    with pytest.raises(SettingsError, match="secure_cookie"):
        load_settings(write(tmp_path, 'session_secret = "' + "x" * 32 + '"\nsecure_cookie = false\n'))


def test_a_short_session_secret_is_refused(tmp_path):
    with pytest.raises(SettingsError, match="session_secret"):
        load_settings(write(tmp_path, 'session_secret = "short"\n'))


def test_mail_defaults_to_implicit_tls_on_465(tmp_path):
    settings = load_settings(write(tmp_path, 'session_secret = "' + "x" * 32 + '"\n'
                                   '[mail]\nhost = "smtp.example.com"\nusername = "k"\npassword = "k"\nfrom_address = "a@b.c"\n'))
    assert (settings.mail.port, settings.mail.implicit_tls) == (465, True)


def test_the_migrate_command_builds_the_tables(tmp_path, monkeypatch, capsys):
    database = tmp_path / "game.db"
    path = write(tmp_path, f'database_url = "sqlite+aiosqlite:///{database}"\nsession_secret = "' + "x" * 32 + '"\n')
    monkeypatch.setenv("TERRAFORMA_SETTINGS", str(path))
    monkeypatch.chdir(tmp_path)
    assert main(["terraforma", "check-settings"]) == 1, "no encryption key yet"
    assert main(["terraforma", "keys", "new"]) == 0
    assert (tmp_path / "keys" / "current.key").exists(), "key_dir is relative to where the server runs"
    assert main(["terraforma", "check-settings"]) == 0
    assert main(["terraforma", "create-tables"]) == 0
    assert main(["terraforma", "create-tables"]) == 0, "running it again changes nothing"
    connection = sqlite3.connect(database)
    try:
        tables = {row[0] for row in connection.execute("select name from sqlite_master where type = 'table'")}
    finally:
        connection.close()
    assert {"accounts", "worlds", "maps", "fighters", "schema_stamp"} <= tables
    assert main(["terraforma", "nonsense"]) == 2


def test_the_development_app_starts_from_the_settings_file(tmp_path, monkeypatch):
    from terraforma.devserver import app

    path = write(tmp_path, f'database_url = "sqlite+aiosqlite:///{tmp_path}/dev.db"\nsession_secret = "' + "x" * 32 + '"\n')
    monkeypatch.setenv("TERRAFORMA_SETTINGS", str(path))
    assert app().title == "TerraForma Example"


# --- the settings file as a secrets file: mounted read-only, and never shown ---------------------------------------------------

SECRET = "hunter2-the-session-secret-value"  # long enough to be valid (33 characters)
SHORT_SECRET = "hunter2-short-secret"


def whole_error(error: BaseException) -> str:
    """Everything a log would hold for this error: its message and the full traceback, chained errors included."""
    return str(error) + "".join(traceback.format_exception(error))


def test_a_settings_file_mounted_read_only_and_through_a_link_loads_and_is_left_alone(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    real = secrets / "settings.toml"
    real.write_text(f'session_secret = "{SECRET}"\n')
    real.chmod(0o400)
    secrets.chmod(0o500)  # a read-only mount: no file may be made or changed here
    link = tmp_path / "linked.toml"
    link.symlink_to(real)
    before = real.stat()
    try:
        assert load_settings(link).session_secret == SECRET
        monkeypatch.setenv("TERRAFORMA_SETTINGS", str(real))
        assert load_settings().session_secret == SECRET, "a path outside the working directory, named in TERRAFORMA_SETTINGS"
    finally:
        secrets.chmod(0o700)
    after = real.stat()
    assert (after.st_mtime_ns, after.st_size, after.st_mode) == (before.st_mtime_ns, before.st_size, before.st_mode)


def test_no_settings_file_is_said_plainly(tmp_path):
    with pytest.raises(SettingsError, match="no settings file") as caught:
        load_settings(tmp_path / "missing.toml")
    assert str(tmp_path / "missing.toml") in str(caught.value)
    assert caught.value.__suppress_context__, "the traceback shows the message, not the error behind it"


def test_a_directory_where_the_file_should_be_is_explained(tmp_path):
    # Docker makes a directory of a bind-mount source that does not exist on the host.
    (tmp_path / "settings.toml").mkdir()
    with pytest.raises(SettingsError, match="is a directory, not a file"):
        load_settings(tmp_path / "settings.toml")


def test_a_file_the_game_may_not_read_is_explained(tmp_path, monkeypatch):
    path = write(tmp_path, f'session_secret = "{SECRET}"\n')
    real_open = Path.open

    def refuse(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse)
    with pytest.raises(SettingsError, match="permission denied.*readable by the user the game runs as"):
        load_settings(path)


def test_a_value_the_file_refuses_is_never_printed(tmp_path):
    path = write(tmp_path, f'session_secret = "{SHORT_SECRET}"\ndatabase_url = 5\nsecure_cookie = false\n')
    with pytest.raises(SettingsError) as caught:
        load_settings(path)
    text = whole_error(caught.value)
    assert SHORT_SECRET not in text
    # It does say which settings are wrong and how.
    assert "session_secret" in text and "database_url" in text and "secure_cookie" in text
    assert "3 problem(s)" in text


def test_a_validator_message_holds_no_secret_either(tmp_path):
    path = write(tmp_path, f'session_secret = "{SECRET}"\nchallenge_purchase_secret = "{SHORT_SECRET}"\n')
    with pytest.raises(SettingsError, match="challenge_purchase_secret") as caught:
        load_settings(path)
    assert SHORT_SECRET not in whole_error(caught.value) and SECRET not in whole_error(caught.value)


def test_a_file_that_is_not_toml_is_reported_without_its_contents(tmp_path):
    path = write(tmp_path, f'session_secret = "{SECRET}\n')  # the closing quote is missing
    with pytest.raises(SettingsError, match="not valid TOML") as caught:
        load_settings(path)
    assert SECRET not in whole_error(caught.value)


def test_a_file_that_is_not_text_is_reported(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_bytes(b'session_secret = "\xff\xfe"\n')
    with pytest.raises(SettingsError, match="not UTF-8"):
        load_settings(path)


def test_the_settings_objects_hide_their_values_when_printed(tmp_path):
    path = write(
        tmp_path,
        f'session_secret = "{SECRET}"\n[mail]\nhost = "smtp.example.com"\nusername = "key-user"\npassword = "mail-password-value"\nfrom_address = "a@b.c"\n',
    )
    settings = load_settings(path)
    for shown in (repr(settings), str(settings), f"{settings}", repr(settings.mail), str(settings.mail), f"{settings!r:>5}"):
        assert SECRET not in shown and "mail-password-value" not in shown and "key-user" not in shown
    assert repr(settings) == "Settings(...)" and repr(settings.mail) == "MailSettings(...)"


def test_the_commands_stop_with_the_reason_and_no_traceback_or_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TERRAFORMA_SETTINGS", str(tmp_path / "missing.toml"))
    for command in (["check-settings"], ["serve"], ["create-tables"], ["keys", "new"]):
        assert main(["terraforma", *command]) == 1, command
        out = capsys.readouterr().out
        assert "no settings file" in out and "Traceback" not in out, command
    path = write(tmp_path, f'session_secret = "{SHORT_SECRET}"\n')
    monkeypatch.setenv("TERRAFORMA_SETTINGS", str(path))
    assert main(["terraforma", "check-settings"]) == 1
    out = capsys.readouterr().out
    assert "session_secret" in out and SHORT_SECRET not in out


def test_the_example_file_is_not_changed_by_loading_it():
    example = ROOT / "settings.example.toml"
    before = (example.read_bytes(), os.stat(example).st_mtime_ns)
    load_settings(example)
    assert (example.read_bytes(), os.stat(example).st_mtime_ns) == before
