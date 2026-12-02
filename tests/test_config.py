from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings, get_settings, secrets_dir


def test_secret_files_fill_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NETBOX_TOKEN", raising=False)
    (tmp_path / "netbox_token").write_text("from-a-file")
    settings = Settings(_secrets_dir=tmp_path, _env_file=None)
    assert settings.netbox_token.get_secret_value() == "from-a-file"


def test_a_secrets_dir_turns_dotenv_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "netbox_token").write_text("from-a-file")
    (tmp_path / ".env").write_text("NETBOX_TOKEN=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NETBOX_TOKEN", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    # In dev there's no secrets dir, and .env is read.
    monkeypatch.delenv("SHARPWIRE_SECRETS_DIR", raising=False)
    assert get_settings.__wrapped__().netbox_token.get_secret_value() == "from-dotenv"
    # With one, .env would outrank the mounted files, so it isn't read at all.
    monkeypatch.setenv("SHARPWIRE_SECRETS_DIR", str(secrets))
    assert get_settings.__wrapped__().netbox_token.get_secret_value() == "from-a-file"


def test_secrets_dont_show_when_settings_are_printed() -> None:
    settings = Settings(_env_file=None)
    shown = f"{settings!r} {settings.model_dump()} {settings.model_dump_json()}"
    for name in ("netbox_token", "netbox_webhook_secret", "routeros_password", "api_token", "oidc_client_secret"):
        secret = getattr(settings, name).get_secret_value()
        assert secret and secret not in shown, name


@pytest.mark.parametrize("name", ["netbox_token", "routeros_password", "oidc_client_secret"])
def test_an_empty_secret_is_refused(name: str) -> None:
    with pytest.raises(ValidationError, match=name):
        Settings(_env_file=None, **{name: ""})  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["netbox_url", "oidc_issuer", "public_url"])
def test_urls_that_carry_secrets_must_be_https_off_localhost(name: str) -> None:
    with pytest.raises(ValidationError, match=f"{name.upper()} must be https"):
        Settings(_env_file=None, **{name: "http://sharpwire.example.org/x"})  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=f"{name.upper()} must be https"):
        Settings(_env_file=None, **{name: "ftp://localhost/x"})  # type: ignore[arg-type]
    for url in (
        "http://localhost:8000/x",
        "http://127.0.0.1:8765",
        "http://[::1]:8000",
        "https://sharpwire.example.org",
    ):
        assert getattr(Settings(_env_file=None, **{name: url}), name) == url  # type: ignore[arg-type]


def test_sharpwire_secrets_dir_wins_over_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/sharpwire.service")
    monkeypatch.setenv("SHARPWIRE_SECRETS_DIR", "/run/secrets")
    assert secrets_dir() == "/run/secrets"


def test_no_secrets_dir_means_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("SHARPWIRE_SECRETS_DIR", raising=False)
    assert secrets_dir() is None
