"""
Load backend/.env (KEY=value lines) into the environment, without any extra package.

Variables that are already set in the real environment always win, so a server's own settings are never
overridden by the file. Lines starting with # and blank lines are ignored; values may be quoted.
The file itself must never be committed (it is in .gitignore); copy .env.example to .env and fill it in.
"""

from __future__ import annotations

import os

HERE = os.path.dirname(os.path.abspath(__file__))


def load(path: str | None = None) -> list[str]:
    """Returns the names of the variables it set (never their values).

    Without a path: when ROADWATCH_ENV is set (for example ROADWATCH_ENV=production python app.py), .env.production
    is read first and .env only fills in what it leaves out. So each environment can have its own file.
    """
    if path is None:
        name = os.getenv("ROADWATCH_ENV", "").strip().lower()
        first = load(os.path.join(HERE, f".env.{name}")) if name.isalnum() else []
        return first + load(os.path.join(HERE, ".env"))
    if not os.path.isfile(path):
        return []
    loaded = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            if key and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded
