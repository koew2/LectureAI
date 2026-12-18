"""Create an ignored .env with random local secrets; never overwrite an existing one."""

import argparse
import os
import secrets
from pathlib import Path


def open_private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--billing", choices=("demo", "yookassa_test"))
    mode = parser.parse_args().billing
    root = Path(__file__).resolve().parents[1]
    destination = root / (f".env.{mode}" if mode else ".env")
    content = (root / ".env.example").read_text(encoding="utf-8")
    password = secrets.token_hex(24)
    content = content.replace("JWT_SECRET=\n", f"JWT_SECRET={secrets.token_urlsafe(48)}\n")
    content = content.replace("POSTGRES_PASSWORD=\n", f"POSTGRES_PASSWORD={password}\n")
    content = content.replace("YOUR_URL_ENCODED_PASSWORD", password)
    if mode:
        database = f"lectureai_{mode}_sandbox"
        content = (
            content.replace("POSTGRES_DB=eduflow", f"POSTGRES_DB={database}")
            .replace("localhost:5432/eduflow", f"localhost:35439/{database}")
            .replace("localhost:6379/0", "localhost:36389/0")
            .replace("UPLOAD_DIR=uploads", f"UPLOAD_DIR=uploads/{mode}")
            .replace("RATE_LIMIT_ENABLED=false", "RATE_LIMIT_ENABLED=true")
            .replace("BILLING_MODE=off", f"BILLING_MODE={mode}")
            .replace("LECTURE_WATCH_INTERVAL_SECONDS=30", "LECTURE_WATCH_INTERVAL_SECONDS=5")
        )
    try:
        with open(destination, "x", encoding="utf-8", opener=open_private_file) as output:
            output.write(content)
    except FileExistsError:
        raise SystemExit(f"{destination.name} already exists. File unchanged.") from None
    print(
        f"Created {destination.name}. Set AI_MODEL and the chosen provider's API key "
        "before processing lectures."
    )


if __name__ == "__main__":
    main()
