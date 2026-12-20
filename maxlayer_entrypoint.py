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


def ensure_table():
    psql(
        "CREATE TABLE IF NOT EXISTS hermes_state_backup ("
        "id integer PRIMARY KEY, archive bytea NOT NULL, "
        "updated_at timestamptz NOT NULL DEFAULT now())"
    )


def restore():
    if not DATABASE_URL:
        log("DATABASE_URL not set; starting with local /opt/data only")
        return
    try:
        ensure_table()
        out = psql(
            "SELECT encode(archive, 'base64') FROM hermes_state_backup WHERE id = 1",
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
        log(f"restored Hermes state from PostgreSQL ({len(raw)} bytes)")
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
        b64 = base64.b64encode(raw).decode()
        sql = (
            "INSERT INTO hermes_state_backup (id, archive, updated_at) "
            f"VALUES (1, decode('{b64}', 'base64'), now()) "
            "ON CONFLICT (id) DO UPDATE SET archive = EXCLUDED.archive, "
            "updated_at = now();"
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
        log(f"backed up Hermes state to PostgreSQL ({len(raw)} bytes, {reason})")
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
    backup("startup")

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
