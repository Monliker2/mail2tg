"""Process-wide singleton: the App context shared by handlers + admin API."""
from __future__ import annotations

from app.appctx import App

app: App | None = None
