from pathlib import Path

WORDS = Path(__file__).with_name("BannedWords.txt").read_text("utf-8").split()


def detect(text: str) -> list[str]:
    return [w for w in WORDS if w in text]
