"""API keys and OAuth client secrets live in the OS keychain (shared with PAW Workbench: same service name) (Windows Credential Manager, macOS Keychain, Secret Service).

An environment variable PAW_APIKEY_<ID> (id upper-cased, '-' -> '_') overrides the keychain,
for scripted runs. Keys are never written to disk by this app, never logged and never displayed.
"""

from __future__ import annotations

import os

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE = "paw-workbench"


def env_var_name(conn_id: str) -> str:
    return "PAW_APIKEY_" + conn_id.upper().replace("-", "_")


def get_api_key(conn_id: str) -> str | None:
    env = os.environ.get(env_var_name(conn_id))
    if env:
        return env
    try:
        return keyring.get_password(SERVICE, conn_id)
    except KeyringError:
        return None


def set_api_key(conn_id: str, api_key: str) -> None:
    api_key = api_key.strip()
    if not api_key:
        raise ValueError("Secret is empty")
    keyring.set_password(SERVICE, conn_id, api_key)


def delete_api_key(conn_id: str) -> None:
    try:
        keyring.delete_password(SERVICE, conn_id)
    except (PasswordDeleteError, KeyringError):
        pass


def key_source(conn_id: str) -> str:
    """'env', 'keychain' or 'missing' (never the key itself)."""
    if os.environ.get(env_var_name(conn_id)):
        return "env"
    try:
        return "keychain" if keyring.get_password(SERVICE, conn_id) else "missing"
    except KeyringError:
        return "missing"


def rename_key(old_id: str, new_id: str) -> None:
    if old_id == new_id:
        return
    try:
        key = keyring.get_password(SERVICE, old_id)
    except KeyringError:
        key = None
    if key:
        keyring.set_password(SERVICE, new_id, key)
        delete_api_key(old_id)
