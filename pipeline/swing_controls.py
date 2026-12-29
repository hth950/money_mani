"""Operator pauses are one-way. None of these controls can allow entry."""

import os

from web.db import connection

STAGES = {
    "screening": ("prepare", "freeze", "turnover", "research", "supplement", "opening"),
    "supplement": ("supplement",),
    "news": ("news",),
    "filings": ("filings",),
    "performance": ("settle", "opening"),
}


def paused(group):
    if group == "holdings":
        return False
    directory = connection.DB_PATH.parent
    if group != "settle" and (
        os.getenv("MONEY_MANI_SWING_PAUSED") == "1" or (directory / ".pause-swing").exists()
    ):
        return True
    return any(group in groups and (directory / f".pause-swing-{stage}").exists()
               for stage, groups in STAGES.items())
