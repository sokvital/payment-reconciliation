"""Настройки тестового Stripe без вывода секретов."""

import os
import tomllib


def get_keys():
    secret = os.getenv("STRIPE_SECRET_KEY", "").strip()
    publishable = os.getenv("STRIPE_PUBLISHABLE_KEY", "").strip()
    path = os.getenv("STRIPE_CLI_CONFIG")
    if path and not (secret and publishable):
        try:
            with open(path, "rb") as file:
                profile = tomllib.load(file)["profiles"]["default"]
            secret = secret or profile.get("test_mode_api_key", "")
            publishable = publishable or profile.get("test_mode_pub_key", "")
        except (OSError, KeyError, ValueError):
            raise RuntimeError("Не удалось прочитать настройки тестового Stripe") from None
    if not secret.startswith(("sk_test_", "rk_test_", "rkcs_test_")) or not publishable.startswith("pk_test_"):
        raise RuntimeError("Укажите тестовые ключи Stripe")
    return secret, publishable
