#!/usr/bin/env python3
"""Run on the owner's Mac. Stage three websites on Vultr without switching DNS.

Private settings/certificates travel over existing verified SSH connections.
Nothing is installed or enabled on the target by this script.
"""
import hashlib
import importlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile
import tempfile

SOURCE = "185.200.179.49"
TARGET = "45.32.102.241"

EXPORT = r"""set -euo pipefail
test "$(id -u)" = 0
umask 077
exec 9>/home/tko-deploy/deploy.lock
flock -w 30 9
exec 8>/run/lock/tko-mno-deploy.lock
flock -w 30 8
export_dir=$(mktemp -d /root/megaev-export.XXXXXX)
trap 'rm -rf -- "$export_dir"' EXIT
python3 - "$export_dir" <<'PY'
import json, os, platform, re, subprocess, sys
from pathlib import Path
out = Path(sys.argv[1])
hosts = ["megaev.ru", "mno.megaev.ru", "ioo.megaev.ru"]
required = [
    "opt/tko-ioo", "opt/tko-mno", "opt/tko-node", "var/www/megaev.ru",
    "etc/tko-ioo.env", "etc/tko-mno.env",
    "etc/systemd/system/tko-ioo.service", "etc/systemd/system/tko-mno.service",
    "home/tko-deploy/.ssh/authorized_keys", "var/lib/mno-deploy/.ssh/authorized_keys",
    "usr/local/sbin/tko-ioo-deploy", "usr/local/sbin/mno-deploy",
    "etc/sudoers.d/tko-ioo-deploy", "etc/sudoers.d/mno-deploy",
    "etc/letsencrypt/accounts",
]
for host in hosts:
    required += [f"etc/letsencrypt/{kind}/{host}" for kind in ("live", "archive")]
    required += [f"etc/letsencrypt/renewal/{host}.conf"]
missing = [p for p in required if not Path("/", p).exists()]
if missing:
    raise SystemExit("Отсутствуют необходимые пути: " + ", ".join(missing))
optional = ["var/lib/tko-ioo", "var/lib/tko-mno",
            "etc/systemd/system/tko-ioo.service.d", "etc/systemd/system/tko-mno.service.d"]
paths = required + [p for p in optional if Path("/", p).exists()]
node = subprocess.check_output(["/opt/tko-node/bin/node", "--version"], text=True).strip()
services = {}
for name in ("tko-ioo", "tko-mno"):
    values = subprocess.check_output(["systemctl", "show", name, "-p", "ActiveState",
        "-p", "User", "-p", "Group", "-p", "WorkingDirectory", "-p", "FragmentPath", "-p", "DropInPaths"], text=True)
    services[name] = dict(line.split("=", 1) for line in values.splitlines() if "=" in line)
renewal = {}
for host in hosts:
    text = Path(f"/etc/letsencrypt/renewal/{host}.conf").read_text()
    renewal[host] = dict(re.findall(r"(?m)^\s*(authenticator|installer|webroot_path)\s*=\s*([^\n]+)", text))
nginx = subprocess.run(["nginx", "-T"], capture_output=True, text=True, check=True)
parts = re.split(r"(?m)^# configuration file ([^\n]+):\n", nginx.stdout)
selected = []
for filename, body in zip(parts[1::2], parts[2::2]):
    names = set()
    for match in re.findall(r"(?m)^\s*server_name\s+([^;]+);", body):
        names.update(match.split())
    if names.intersection(hosts):
        selected.append((filename, body))
if not selected:
    raise SystemExit("Не найдены конфигурации Nginx указанных сайтов.")
(out / "nginx-reference.txt").write_text("\n".join(f"# {p}\n{body}" for p, body in selected))
metadata = {"architecture": platform.machine(), "node": node, "services": services,
            "renewal": renewal, "nginx_files": [p for p, _ in selected], "paths": paths}
(out / "migration-metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
(out / "paths.txt").write_text("\n".join(paths) + "\n")
PY
tar --exclude=opt/tko-ioo/node_modules --exclude=opt/tko-mno/node_modules \
    -czf - -C / -T "$export_dir/paths.txt" -C "$export_dir" migration-metadata.json nginx-reference.txt
"""

PROBE = """python3 - <<'PY'
import json, os, platform, shutil
print(json.dumps({"uid": os.getuid(), "architecture": platform.machine(), "free": shutil.disk_usage("/root").free}))
PY
"""

IMPORT = r"""set -euo pipefail
test "$(id -u)" = 0
umask 077
stage=$(mktemp -d /root/megaev-import.XXXXXX)
cat > "$stage/payload.tar.gz"
python3 - "$stage" __DIGEST__ <<'PY'
import hashlib, json, os, shutil, sys, tarfile
from pathlib import Path
stage = Path(sys.argv[1])
payload = stage / "payload.tar.gz"
digest = hashlib.sha256()
with payload.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
if digest.hexdigest() != sys.argv[2]:
    raise SystemExit("Контрольная сумма не совпадает. Архив не распакован.")
with tarfile.open(payload, "r:gz") as archive:
    total = sum(m.size for m in archive.getmembers() if m.isfile())
    if shutil.disk_usage(stage).free < total + 256 * 1024 * 1024:
        raise SystemExit("Недостаточно места для распаковки. Работающие службы не изменены.")
    # Python 3.12 data-filter rejects paths and links escaping the closed staging directory.
    archive.extractall(stage / "files", filter="data")
metadata = json.loads((stage / "files/migration-metadata.json").read_text())
payload.unlink()
print("Копирование завершено. Каталог: " + str(stage))
print(json.dumps({"architecture": metadata["architecture"], "node": metadata["node"],
    "services": metadata["services"], "renewal": metadata["renewal"],
    "nginx_files": metadata["nginx_files"]}, ensure_ascii=False, indent=2))
PY
"""


def ssh_commands(home):
    key = home / ".ssh/training-bot-firstvds-ed25519"
    known = home / ".ssh/training-bot-known_hosts"
    helper = home / "Parallels/Gateway Administration"
    for path in (key, known, helper / "manage.py"):
        if not path.exists():
            raise SystemExit("Не найден локальный файл: " + str(path))
    sys.path.insert(0, str(helper))
    manage = importlib.import_module("manage")
    server = list(manage.SERVER)
    if not server or server[-1] != "root@" + TARGET:
        raise SystemExit("В Gateway Administration указан другой сервер. Копирование остановлено.")
    common = ["-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
              "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=8"]
    source = ["ssh"] + common + ["-o", "StrictHostKeyChecking=yes", "-o",
        "UserKnownHostsFile=" + str(known), "-i", str(key), "root@" + SOURCE]
    proxy = shlex.join(list(manage.GATEWAY) + ["sudo", "-n", "ip", "netns", "exec",
                                             "transport", "/usr/bin/nc", TARGET, "22"])
    target = server[:-1] + common + ["-o", "StrictHostKeyChecking=yes", "-o", "ProxyCommand=" + proxy, server[-1]]
    return source, target


def check_result(result, stage):
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(stage + ": " + (message[-6000:] or "SSH завершился с ошибкой"))


def main():
    if sys.platform != "darwin":
        raise SystemExit("Запустите этот файл на вашем Mac, где сохранены SSH-ключи.")
    source, target = ssh_commands(Path.home())
    probe = subprocess.run(target + ["bash", "-s"], input=PROBE.encode(), capture_output=True, timeout=60)
    check_result(probe, "Проверка нового сервера")
    target_info = json.loads(probe.stdout)
    if target_info["uid"] != 0:
        raise SystemExit("Для закрытого каталога миграции требуется root.")
    print("Собираю копию сайтов на старом сервере…", flush=True)
    # Private, short-lived local cache. Key material is never sent to this chat or GitHub.
    with tempfile.TemporaryDirectory(prefix="megaev-migration-") as temporary:
        archive = Path(temporary) / "payload.tar.gz"
        descriptor = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            exported = subprocess.run(source + ["bash", "-s"], input=EXPORT.encode(), stdout=output,
                                      stderr=subprocess.PIPE, timeout=600)
        check_result(exported, "Копирование со старого сервера")
        with tarfile.open(archive, "r:gz") as bundle:
            metadata = json.load(bundle.extractfile("migration-metadata.json"))
            unpacked = sum(m.size for m in bundle.getmembers() if m.isfile())
        if metadata["architecture"] != target_info["architecture"]:
            raise SystemExit("Архитектуры серверов различаются. Бинарные файлы не перенесены.")
        if archive.stat().st_size + unpacked + 256 * 1024 * 1024 > target_info["free"]:
            raise SystemExit("На новом сервере недостаточно места для закрытой копии.")
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        command = IMPORT.replace("__DIGEST__", digest.hexdigest())
        print("Копирую в закрытый каталог нового сервера…", flush=True)
        with archive.open("rb") as stream:
            imported = subprocess.run(target + ["bash", "-c", shlex.quote(command)], stdin=stream,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
        check_result(imported, "Копирование на новый сервер")
        print(imported.stdout.decode("utf-8"), end="")
    print("DNS, службы сайтов и VPN не переключались.")


if __name__ == "__main__":
    main()
