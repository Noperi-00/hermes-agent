#!/usr/bin/env python3
"""Maxlayer entrypoint for Hermes Agent.

- Restores /opt/data from a PostgreSQL backup table (DATABASE_URL) when present.
- Writes Hermes config for a custom OpenAI-compatible endpoint from env vars.
- Runs `hermes gateway run` as the unprivileged `hermes` user.
- Periodically backs up /opt/data to PostgreSQL and once more on SIGTERM.

Secrets are read from environment variables only and are never printed.
"""
import base64
import io
import os
import pwd
import secrets
import signal
import subprocess
import sys
import tarfile
import threading
import time

DATA_DIR = os.environ.get("HERMES_HOME", "/opt/data")
HERMES_BIN = "/opt/hermes/.venv/bin/hermes"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
SYNC_SECONDS = int(os.environ.get("HERMES_SYNC_SECONDS", "300"))
EXCLUDE_TOP = {"logs", "cache", ".cache", "tmp", ".local"}

stop_event = threading.Event()
gateway_proc = None


def log(msg):
    print(f"[maxlayer-entrypoint] {msg}", flush=True)


def psql(sql, input_text=None, capture=False):
    cmd = ["psql", DATABASE_URL, "-v", "ON_ERROR_STOP=1", "-q"]
    if capture:
        cmd += ["-t", "-A"]
    cmd += ["-c", sql]
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=capture,
        timeout=600,
    )


def memory_chars():
    total = 0
    for name in ("MEMORY.md", "USER.md"):
        path = os.path.join(DATA_DIR, "memories", name)
        try:
            with open(path, encoding="utf-8") as fh:
                total += len(fh.read().strip())
        except OSError:
            pass
    return total


def ensure_table():
    psql(
        "CREATE TABLE IF NOT EXISTS hermes_state_backups ("
        "id bigserial PRIMARY KEY, archive bytea NOT NULL, "
        "archive_bytes bigint NOT NULL, memory_chars integer NOT NULL DEFAULT 0, "
        "created_at timestamptz NOT NULL DEFAULT now())"
    )


def restore():
    if not DATABASE_URL:
        log("DATABASE_URL not set; starting with local /opt/data only")
        return
    try:
        ensure_table()
        out = psql(
            "SELECT encode(archive, 'base64') FROM hermes_state_backups "
            "ORDER BY id DESC LIMIT 1",
            capture=True,
        )
        b64 = "".join(out.stdout.split())
        if not b64:
            # Migrate the original single-row backup table, if present.
            out = psql(
                "SELECT encode(archive, 'base64') FROM hermes_state_backup "
                "WHERE id = 1",
                capture=True,
            )
            b64 = "".join(out.stdout.split())
        if not b64:
            log("no previous Hermes state backup found; fresh start")
            return
        raw = base64.b64decode(b64)
        os.makedirs(DATA_DIR, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            tf.extractall(DATA_DIR, filter="data")
        log(
            f"restored Hermes state from PostgreSQL ({len(raw)} bytes, "
            f"memory_chars={memory_chars()})"
        )
    except Exception as exc:  # keep booting even if restore fails
        log(f"restore failed, continuing with local state: {exc.__class__.__name__}")


def make_archive():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in sorted(os.listdir(DATA_DIR)):
            if name in EXCLUDE_TOP:
                continue
            tf.add(os.path.join(DATA_DIR, name), arcname=name, recursive=True)
    return buf.getvalue()


def backup(reason):
    if not DATABASE_URL:
        return
    try:
        ensure_table()
        raw = make_archive()
        chars = memory_chars()
        # Never let an empty/fresh container replace a remembered state.
        prev = psql(
            "SELECT memory_chars FROM hermes_state_backups "
            "ORDER BY id DESC LIMIT 1",
            capture=True,
        ).stdout.strip()
        if chars == 0 and prev.isdigit() and int(prev) > 0:
            log(f"backup skipped ({reason}): memory is empty but previous backup has memory")
            return
        b64 = base64.b64encode(raw).decode()
        sql = (
            "INSERT INTO hermes_state_backups "
            "(archive, archive_bytes, memory_chars) "
            f"VALUES (decode('{b64}', 'base64'), {len(raw)}, {chars});"
            "DELETE FROM hermes_state_backups WHERE id NOT IN "
            "(SELECT id FROM hermes_state_backups ORDER BY id DESC LIMIT 12);"
        )
        # Feed SQL via stdin so the archive is not exposed in argv.
        proc = subprocess.run(
            ["psql", DATABASE_URL, "-v", "ON_ERROR_STOP=1", "-q"],
            input=sql,
            text=True,
            capture_output=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[-500:])
        log(
            f"backed up Hermes state to PostgreSQL ({len(raw)} bytes, "
            f"memory_chars={chars}, {reason})"
        )
    except Exception as exc:
        log(f"backup failed ({reason}): {exc.__class__.__name__}")


def sync_loop():
    while not stop_event.wait(SYNC_SECONDS):
        backup("periodic")


def write_config():
    os.makedirs(DATA_DIR, exist_ok=True)
    model = os.environ.get("HERMES_MODEL_NAME", "deepseek-v4.1-flash-1214")
    base_url = os.environ.get("HERMES_BASE_URL", "https://api.aiprime.shop/v1")
    config_path = os.path.join(DATA_DIR, "config.yaml")
    if not os.path.exists(config_path) or os.environ.get("HERMES_FORCE_CONFIG") == "1":
        with open(config_path, "w", encoding="utf-8") as fh:
            fh.write(
                "model:\n"
                "  provider: custom\n"
                f"  default: {model}\n"
                f"  base_url: {base_url}\n"
                "  key_env: AIPRIME_API_KEY\n"
                "memory:\n"
                "  memory_enabled: true\n"
                "  user_profile_enabled: true\n"
            )
        log("wrote Hermes config.yaml for custom endpoint")

    env_path = os.path.join(DATA_DIR, ".env")
    existing = {}
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    existing[key.strip()] = value.strip()
    for key in (
        "AIPRIME_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USERS",
        "TELEGRAM_HOME_CHANNEL",
        "API_SERVER_KEY",
    ):
        value = os.environ.get(key, "").strip()
        if value:
            existing[key] = value
    existing.setdefault("API_SERVER_ENABLED", "true")
    existing.setdefault("API_SERVER_HOST", "0.0.0.0")
    existing.setdefault("API_SERVER_PORT", "8642")
    if not existing.get("API_SERVER_KEY"):
        existing["API_SERVER_KEY"] = secrets.token_hex(32)
    with open(env_path, "w", encoding="utf-8") as fh:
        for key in sorted(existing):
            fh.write(f"{key}={existing[key]}\n")
    os.chmod(env_path, 0o600)
    log("wrote Hermes .env from environment variables")


def seed_memory():
    """Seed built-in memory once when both stores are empty."""
    marker = os.path.join(DATA_DIR, ".maxlayer-memory-seeded")
    if os.path.exists(marker) or memory_chars() > 0:
        return
    memories = os.path.join(DATA_DIR, "memories")
    os.makedirs(memories, exist_ok=True)
    with open(os.path.join(memories, "MEMORY.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "Hermes runs on Maxlayer in Europe with Telegram as the chat platform; "
            "state is backed up to the hermes-memory PostgreSQL database every 5 minutes.\n§\n"
            "Use only the deepseek-v4.1-flash-1214 model through the custom "
            "OpenAI-compatible endpoint; do not switch models unless the user asks.\n§\n"
            "Do not restart or redeploy Hermes unless the user explicitly says to. "
            "The web dashboard was checked and dropped; do not enable it unless asked.\n"
        )
    with open(os.path.join(memories, "USER.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "The user speaks Persian; reply in Persian unless they switch language.\n§\n"
            "The user enters usernames, passwords, API keys and tokens personally; "
            "never ask for secrets in chat.\n§\n"
            "The user prefers short, direct updates and decides quickly; "
            "when they say to drop something, drop it immediately.\n"
        )
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write("seeded\n")
    log(f"seeded Hermes built-in memory (memory_chars={memory_chars()})")


def chown_data():
    try:
        entry = pwd.getpwnam("hermes")
    except KeyError:
        return None
    for root, dirs, files in os.walk(DATA_DIR):
        os.chown(root, entry.pw_uid, entry.pw_gid)
        for name in dirs + files:
            try:
                os.chown(os.path.join(root, name), entry.pw_uid, entry.pw_gid)
            except OSError:
                pass
    return entry


def main():
    global gateway_proc
    os.makedirs(DATA_DIR, exist_ok=True)
    restore()
    write_config()
    seed_memory()
    entry = chown_data()

    env = dict(os.environ)
    env["HOME"] = DATA_DIR
    env["HERMES_HOME"] = DATA_DIR
    env["API_SERVER_ENABLED"] = "true"
    env["API_SERVER_HOST"] = "0.0.0.0"
    env["API_SERVER_PORT"] = env.get("API_SERVER_PORT", "8642")
    env["PATH"] = "/opt/hermes/.venv/bin:" + env.get("PATH", "/usr/bin:/bin")

    def handle_signal(signum, _frame):
        log(f"received signal {signum}; backing up and stopping gateway")
        stop_event.set()
        backup("shutdown")
        if gateway_proc and gateway_proc.poll() is None:
            gateway_proc.terminate()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    threading.Thread(target=sync_loop, daemon=True).start()
    # No startup backup: a fresh container must never overwrite remembered state.

    preexec = None
    if entry is not None and os.geteuid() == 0:
        def preexec():
            os.setgid(entry.pw_gid)
            os.setuid(entry.pw_uid)

    while not stop_event.is_set():
        log("starting hermes gateway run")
        gateway_proc = subprocess.Popen(
            [HERMES_BIN, "gateway", "run"],
            cwd=DATA_DIR,
            env=env,
            preexec_fn=preexec,
        )
        gateway_proc.wait()
        if stop_event.is_set():
            break
        log("gateway exited; restarting in 5 seconds")
        time.sleep(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
# memory persistence deploy trigger 2026-12-21
