"""Запуск локальной пересылки вебхуков без вывода секрета подписи."""

import os
from pathlib import Path
import subprocess
import sys


root = Path(__file__).resolve().parent.parent
config = root / ".tools" / "stripe-config.toml"
candidates = list((root / ".tools" / "node_modules" / "@stripe").glob("cli-*/bin/stripe.exe"))
if not candidates or not config.is_file():
    print("Не найдены Stripe CLI или его локальная конфигурация.", file=sys.stderr)
    sys.exit(1)

cli = str(candidates[0])
common = [cli, "listen", "--config", str(config)]
try:
    result = subprocess.run(common + ["--print-secret"], capture_output=True, text=True, check=True)
    secret = result.stdout.strip()
    if not secret.startswith("whsec_") or "\n" in secret:
        raise ValueError("Stripe CLI не вернул секрет подписи")
    secret_file = root / ".tools" / "stripe-webhook-secret"
    secret_file.write_text(secret, encoding="utf-8")
    os.chmod(secret_file, 0o600)
    port = os.environ.get("APP_PORT", "8000")
    print("Пересылка вебхуков запущена. Для остановки нажмите Ctrl+C.", flush=True)
    subprocess.run(common + ["--events", "payment_intent.succeeded", "--forward-to",
                             f"http://localhost:{port}/api/webhooks/stripe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
except KeyboardInterrupt:
    print("Пересылка остановлена.")
except (OSError, subprocess.CalledProcessError, ValueError):
    print("Не удалось запустить Stripe CLI. Проверьте тестовую песочницу и сеть.", file=sys.stderr)
    sys.exit(1)
