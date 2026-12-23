"""Configuration management with multi-provider support.

The config file lives next to the executable on the USB stick.
API keys can be stored either:
  - plaintext (convenient, but readable by anyone with the stick)
  - encrypted with a user passphrase (prompted on app start)

The user can configure keys for any/all three providers (Anthropic, OpenAI,
Google) and switch the active provider at runtime via the tray menu.
"""
from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC


def app_dir() -> Path:
    """Directory where the executable lives (USB root when frozen)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


CONFIG_PATH = app_dir() / "screensense.json"

# Provider IDs and their default models.
PROVIDER_IDS = ("anthropic", "openai", "google", "openwebui")


@dataclass
class Config:
    # Active provider — which one to actually use for API calls.
    provider: str = "anthropic"
    # Per-provider model selection. Falls back to a provider default if missing.
    models: dict = field(default_factory=dict)

    # Per-provider API keys. Either *_plaintext or *_encrypted is set; not both.
    # Stored as a dict so we can add providers without breaking existing configs.
    keys_plaintext: dict = field(default_factory=dict)    # {provider_id: api_key}
    keys_encrypted: dict = field(default_factory=dict)    # {provider_id: encrypted_b64}
    salt_b64: Optional[str] = None   # one salt shared across all encrypted keys

    # Per-provider extra config (base URLs for self-hosted servers, etc.).
    # Stored as {provider_id: {"base_url": "..."}}.
    extras: dict = field(default_factory=dict)

    # Hotkeys
    hotkey: str = "ctrl+shift+space"
    quiz_hotkey: str = "ctrl+shift+q"
    region_hotkey: str = "ctrl+shift+r"
    region_quiz_hotkey: str = "ctrl+shift+z"
    # Optional mouse-button hotkeys. Each action can additionally be triggered
    # by a mouse chord (with or without keyboard modifiers). Empty string = no
    # mouse binding for that action. Format examples: "mouse_button_5",
    # "ctrl+mouse_button_4", "shift+middle_click", "middle_click".
    hotkey_mouse: str = ""
    quiz_hotkey_mouse: str = ""
    region_hotkey_mouse: str = ""
    region_quiz_hotkey_mouse: str = ""

    # Output routing. "screen" = normal on-screen panel/overlay.
    # "telegram" = send answers to a Telegram chat, suppress on-screen UI
    # (errors still show on screen so a misconfig isn't silent).
    output_mode: str = "screen"          # "screen" | "telegram"
    telegram_token: str = ""             # bot token from @BotFather
    telegram_chat_id: str = ""           # destination chat id

    # Remote trigger server. When enabled, ScreenSense serves a small mobile
    # web page on the LAN. Any device with the shared bookmark URL (which
    # includes a secret token) can trigger ask/quiz actions remotely. For
    # these remote triggers, the answer ALWAYS routes to Telegram regardless
    # of output_mode — the whole point is to keep the host computer silent.
    # Requires Telegram to be configured (token + chat_id).
    trigger_server_enabled: bool = False
    trigger_server_port: int = 7474
    trigger_server_token: str = ""       # auto-generated when enabled

    # Highlight overlay accessibility settings
    highlight_enabled: bool = True       # False = quiz answers only in the panel
    highlight_dim_background: bool = True
    highlight_pulse: bool = True
    highlight_outline_width: int = 8
    highlight_color_rgb: tuple = (255, 230, 0)

    # ---- legacy / migration fields (kept so old configs still load) ----
    # If an older config is found with these single-provider fields, we
    # migrate them into the new multi-provider dicts during load().
    api_key_plaintext: Optional[str] = None
    api_key_encrypted: Optional[str] = None
    model: Optional[str] = None

    @classmethod
    def load(cls) -> "Config":
        if not CONFIG_PATH.exists():
            return cls()
        try:
            data = json.loads(CONFIG_PATH.read_text())
        except (OSError, json.JSONDecodeError):
            return cls()
        # Only pass through fields we know about; ignore extras silently.
        known = {k: v for k, v in data.items() if k in cls.__annotations__}
        cfg = cls(**known)
        cfg._migrate_legacy()
        return cfg

    def _migrate_legacy(self) -> None:
        """Move old single-provider fields into the new multi-provider dicts."""
        if self.api_key_plaintext and "anthropic" not in self.keys_plaintext:
            self.keys_plaintext["anthropic"] = self.api_key_plaintext
        if self.api_key_encrypted and "anthropic" not in self.keys_encrypted:
            self.keys_encrypted["anthropic"] = self.api_key_encrypted
        if self.model and "anthropic" not in self.models:
            self.models["anthropic"] = self.model
        # Don't clear the old fields — we keep them around so older binaries
        # using this config still work. They'll just be ignored.

    def save(self) -> None:
        CONFIG_PATH.write_text(json.dumps(asdict(self), indent=2))

    def model_for(self, provider_id: str) -> Optional[str]:
        """Get the user's chosen model for a provider, or None if not set."""
        return self.models.get(provider_id)

    def has_key_for(self, provider_id: str) -> bool:
        """True if any key (plaintext or encrypted) is stored for the provider."""
        return (
            provider_id in self.keys_plaintext
            or provider_id in self.keys_encrypted
        )

    def store_key(self, provider_id: str, api_key: str, passphrase: Optional[str]) -> None:
        """Save a provider's key, replacing any copy stored the other way.

        Each key must exist in one form only: a leftover plaintext copy would
        defeat the encryption, and is also the one that gets used.
        """
        if passphrase:
            salt = base64.b64decode(self.salt_b64) if self.salt_b64 else None
            enc, salt_b64 = encrypt_api_key(api_key, passphrase, salt=salt)
            self.keys_encrypted[provider_id] = enc
            self.salt_b64 = salt_b64
            self.keys_plaintext.pop(provider_id, None)
        else:
            self.keys_plaintext[provider_id] = api_key
            self.keys_encrypted.pop(provider_id, None)
        if provider_id == "anthropic":
            # Otherwise _migrate_legacy() would bring the old key back on load.
            self.api_key_plaintext = None
            self.api_key_encrypted = None

    def configured_providers(self) -> list[str]:
        """List of provider IDs the user has set up keys for."""
        return [p for p in PROVIDER_IDS if self.has_key_for(p)]


# ---- Key encryption ----

def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000)
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode()))


def encrypt_api_key(api_key: str, passphrase: str, salt: Optional[bytes] = None) -> tuple[str, str]:
    """Returns (encrypted_b64, salt_b64). Pass an existing salt to reuse one across keys."""
    if salt is None:
        salt = os.urandom(16)
    key = _derive_key(passphrase, salt)
    token = Fernet(key).encrypt(api_key.encode())
    return token.decode(), base64.b64encode(salt).decode()


def decrypt_api_key(encrypted_b64: str, salt_b64: str, passphrase: str) -> str:
    salt = base64.b64decode(salt_b64)
    key = _derive_key(passphrase, salt)
    try:
        return Fernet(key).decrypt(encrypted_b64.encode()).decode()
    except InvalidToken as e:
        raise ValueError("Wrong passphrase") from e
