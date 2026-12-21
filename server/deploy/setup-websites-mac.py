#!/usr/bin/env python3
"""Mac coordinator: install staged websites, then test the target before DNS."""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("copy_websites", HERE / "copy-websites.py")
copy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copy)

AI_CHECK = r"""import os, subprocess
from pathlib import Path
def load(path):
    values = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values
for name in ("tko-ioo", "tko-mno"):
    config = load(Path(f"/etc/{name}.env"))
    if not config.get("OPENAI_API_KEY"):
        raise SystemExit("В настройках " + name + " нет ключа.")
    print("Проверяю OpenAI для " + name + " (ключ не выводится)…", flush=True)
    env = {**os.environ, "OPENAI_API_KEY": config["OPENAI_API_KEY"],
           "OPENAI_MODEL": config.get("OPENAI_MODEL") or "gpt-4.1-mini"}
    subprocess.run(["/opt/tko-node/bin/node", "/opt/tko-ioo/server/check-openai.js"],
        env=env, check=True, timeout=45, stdin=subprocess.DEVNULL)
"""

PUBLIC_CHECK = r"""import hashlib, json, subprocess
from pathlib import Path
target = "45.32.102.241"
def fetch(host, path, scheme="https"):
    port = "443" if scheme == "https" else "80"
    return subprocess.check_output(["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
        "--connect-timeout", "10", "--max-time", "30", "--resolve", host + ":" + port + ":" + target,
        scheme + "://" + host + path])
for host in ("megaev.ru", "ioo.megaev.ru", "mno.megaev.ru"):
    if fetch(host, "/.well-known/acme-challenge/megaev-migration-check", "http") != b"megaev-webroot-ok":
        raise SystemExit("Недоступен каталог продления сертификата: " + host)
policy = fetch("megaev.ru", "/politika-persdan")
if policy != Path("/var/www/megaev.ru/politika-persdan.html").read_bytes():
    raise SystemExit("Страница политики на новом сервере отличается от исходной.")
for host in ("ioo.megaev.ru", "mno.megaev.ru"):
    if json.loads(fetch(host, "/healthz")).get("status") != "ok":
        raise SystemExit("Не прошёл проверку " + host)
    if b"<!doctype html" not in fetch(host, "/").lower():
        raise SystemExit("Не открывается интерфейс " + host)
key = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()
print(json.dumps({"websites": "HTTPS OK on " + target, "policy_sha256": hashlib.sha256(policy).hexdigest(),
    "old_known_host": "185.200.179.49 " + " ".join(key[:2])}))
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage")
    args = parser.parse_args()
    if sys.platform != "darwin":
        raise SystemExit("Запустите этот файл на Mac с настроенными SSH-ключами.")
    if not re.fullmatch(r"/root/megaev-import\.[A-Za-z0-9]+", args.stage):
        raise SystemExit("Укажите каталог, который вывел скрипт копирования.")
    source, target = copy.ssh_commands(Path.home())
    print("Устанавливаю сайты на новом VPS…", flush=True)
    result = subprocess.run(target + ["python3", "-", shlex.quote(args.stage)],
        input=(HERE / "install-websites.py").read_bytes(), timeout=1800)
    if result.returncode:
        raise SystemExit("Установка не завершена. DNS оставьте на старом сервере; пришлите последние строки вывода.")
    print("Проверяю HTTPS снаружи по новому IP до смены DNS…", flush=True)
    public = subprocess.run(source + ["python3", "-"], input=PUBLIC_CHECK.encode(), capture_output=True, timeout=150)
    copy.check_result(public, "Внешняя проверка сайтов")
    report = json.loads(public.stdout)
    print(report["websites"])
    print("Страница политики совпадает с оригиналом.", flush=True)
    checked = subprocess.run(target + ["python3", "-"], input=AI_CHECK.encode(), timeout=120)
    if checked.returncode:
        raise SystemExit("Сайты установлены, но OpenAI не прошёл проверку. DNS пока не переключайте.")
    host_key = subprocess.run(target + ["cat", "/etc/ssh/ssh_host_ed25519_key.pub"], capture_output=True, timeout=30)
    copy.check_result(host_key, "Чтение публичного host key")
    parts = host_key.stdout.decode().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise SystemExit("Не найден публичный ED25519 host key нового сервера.")
    print("\nГОТОВО К ПЕРЕКЛЮЧЕНИЮ DNS. Три сайта и OpenAI проверены. DNS не менялся.")
    print("Публичные строки для server/deploy/known_hosts обоих репозиториев:")
    print(report["old_known_host"])
    print(copy.TARGET + " " + " ".join(parts[:2]))


if __name__ == "__main__":
    main()
