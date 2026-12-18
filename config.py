import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass
class Config:
    bot_token: str
    primary_target_username: str
    owner_usernames: list[str]
    owner_ids: list[int]
    owner_claim_key: str
    db_path: Path


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or "TOKEN_SHU_YERGA" in token:
        raise ValueError(
            "BOT_TOKEN topilmadi! @BotFather dan olingan tokenni .env fayliga yozing."
        )

    raw_unames = os.getenv(
        "OWNER_USERNAMES",
        os.getenv("OWNER_USERNAME", "Muso_Mirhamidov,Abduqodir12345678"),
    )
    owner_usernames: list[str] = []
    for part in raw_unames.split(","):
        cleaned = part.strip().lstrip("@")
        if cleaned and cleaned.lower() not in {u.lower() for u in owner_usernames}:
            owner_usernames.append(cleaned)
    if not owner_usernames:
        owner_usernames = ["Muso_Mirhamidov"]

    raw_ids = os.getenv("OWNER_IDS", os.getenv("OWNER_ID", "8316676735"))
    owner_ids: list[int] = []
    for part in raw_ids.split(","):
        cleaned = part.strip()
        if cleaned.isdigit() and int(cleaned) > 0:
            uid = int(cleaned)
            if uid not in owner_ids:
                owner_ids.append(uid)

    claim_key = os.getenv("OWNER_CLAIM_KEY", "tafakkur_owner_777").strip()

    data_dir = BASE_DIR / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return Config(
        bot_token=token,
        primary_target_username=owner_usernames[0],
        owner_usernames=owner_usernames,
        owner_ids=owner_ids,
        owner_claim_key=claim_key,
        db_path=data_dir / "tafakkur_anon.db",
    )
