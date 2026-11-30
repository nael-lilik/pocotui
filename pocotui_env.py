#!/usr/bin/env python3
"""Shared .env loader for pocotui and telegram_bot."""
import os
import shlex


def _trusted(path):
    """.env dari direktori kerja hanya dipakai jika milik kita/root dan tidak bisa ditulis orang lain.

    Mencegah root yang menjalankan program dari direktori bersama (mis. /tmp) memuat
    .env yang ditanam pengguna lain (mis. POCOTUI_STREAMLIT menunjuk program jahat).
    """
    try:
        st = os.stat(path)
    except OSError:
        return True  # tidak ada: biarkan loader melewatinya
    return st.st_uid in (0, os.geteuid()) and not st.st_mode & 0o022


def load_project_env(env_path=None):
    """Load KEY=VALUE pairs from env file(s). Returns path loaded or None."""
    paths = []
    configured = os.environ.get("POCOTUI_ENV_FILE")
    if configured:
        paths.append(configured)
    if env_path:
        paths.append(env_path)
    base = os.path.dirname(os.path.abspath(__file__))
    cwd_env = os.path.join(os.getcwd(), ".env")
    paths.extend([
        os.path.join(base, ".env"),
        "/etc/pocotui/.env",
        cwd_env,
    ])
    for path in dict.fromkeys(paths):
        if path == cwd_env and not _trusted(path):
            continue
        try:
            with open(path) as env_file:
                for number, line in enumerate(env_file, 1):
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("export "):
                        line = line[7:].lstrip()
                    if "=" not in line:
                        raise ValueError("%s:%d: expected KEY=VALUE" % (path, number))
                    key, raw_value = line.split("=", 1)
                    key = key.strip()
                    if not key or not (key[0].isalpha() or key[0] == "_") or not all(
                            c.isalnum() or c == "_" for c in key):
                        raise ValueError("%s:%d: invalid env var name" % (path, number))
                    try:
                        values = shlex.split(raw_value, comments=True)
                    except ValueError as error:
                        raise ValueError("%s:%d: %s" % (path, number, error)) from error
                    if len(values) > 1:
                        raise ValueError("%s:%d: quote values with spaces" % (path, number))
                    os.environ.setdefault(key, values[0] if values else "")
            return path
        except FileNotFoundError:
            continue
    return None
