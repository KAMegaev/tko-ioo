#!/usr/bin/env python3
"""Install a previously staged website copy on the new VPS. Run as root there."""
import argparse
import configparser
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

HOSTS = ("megaev.ru", "mno.megaev.ru", "ioo.megaev.ru")
SERVICES = {"tko-ioo": ("tko", "/opt/tko-ioo", 8787, "ioo.megaev.ru"),
            "tko-mno": ("tko-mno", "/opt/tko-mno", 8788, "mno.megaev.ru")}
NGINX_CONFIG = """# Website migration: no global/VPN configuration is imported.
server {
    listen 80;
    listen [::]:80;
    server_name megaev.ru mno.megaev.ru ioo.megaev.ru;
    location ^~ /.well-known/acme-challenge/ { root /var/www/letsencrypt; }
    location / { return 301 https://$host$request_uri; }
}
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name megaev.ru;
    ssl_certificate /etc/letsencrypt/live/megaev.ru/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/megaev.ru/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    root /var/www/megaev.ru;
    index index.html;
    charset utf-8;
    location ~ /\\.(?!well-known/) { deny all; }
    location = /politika-persdan { default_type text/html; try_files /politika-persdan.html =404; }
    location / { try_files $uri $uri.html $uri/ =404; }
}
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name ioo.megaev.ru;
    ssl_certificate /etc/letsencrypt/live/ioo.megaev.ru/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/ioo.megaev.ru/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 24m;
    client_body_timeout 120s;
    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 310s;
        proxy_send_timeout 120s;
        proxy_buffering off;
        proxy_request_buffering off;
    }
}
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name mno.megaev.ru;
    ssl_certificate /etc/letsencrypt/live/mno.megaev.ru/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mno.megaev.ru/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 34m;
    client_body_timeout 60s;
    location / {
        proxy_pass http://127.0.0.1:8788;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 180s;
        proxy_buffering off;
        proxy_request_buffering off;
    }
}
"""


def parse_env(path):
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


class Installer:
    def __init__(self, stage, root=Path("/"), runner=subprocess.run, sleep=time.sleep):
        self.stage = stage
        self.files = stage / "files"
        self.root = root
        self.run = runner
        self.sleep = sleep
        self.marker = self.live("var/lib/megaev-migration.json")

    def live(self, relative):
        return self.root / str(relative).lstrip("/")

    def command(self, *args, **kwargs):
        return self.run([str(arg) for arg in args], check=True, **kwargs)

    def preflight(self):
        metadata = json.loads((self.files / "migration-metadata.json").read_text())
        if metadata["architecture"] != platform.machine():
            raise RuntimeError("Архитектура копии отличается от нового сервера.")
        for name, (user, working, port, host) in SERVICES.items():
            info = metadata["services"][name]
            if info["User"] != user or info["Group"] != user or info["WorkingDirectory"] != working or info["DropInPaths"]:
                raise RuntimeError("Нестандартная конфигурация службы " + name + ". Нужна отдельная проверка.")
            unit = configparser.ConfigParser(interpolation=None, strict=False)
            unit.read(self.files / f"etc/systemd/system/{name}.service")
            if unit.get("Service", "User") != user or unit.get("Service", "WorkingDirectory") != working:
                raise RuntimeError("Unit не совпадает с данными копии: " + name)
            if unit.get("Service", "EnvironmentFile") != f"/etc/{name}.env":
                raise RuntimeError("В unit указан другой env-файл: " + name)
            env = parse_env(self.files / f"etc/{name}.env")
            if env.get("PUBLIC_ORIGIN") != "https://" + host or int(env.get("PORT") or port) != port:
                raise RuntimeError("В копии задан другой домен или порт: " + name)
            if not env.get("OPENAI_API_KEY"):
                raise RuntimeError("В копии не задан API-ключ: " + name)
        for host in HOSTS:
            if metadata["renewal"][host].get("authenticator") != "webroot" or "/var/www/letsencrypt" not in metadata["renewal"][host].get("webroot_path", ""):
                raise RuntimeError("Нестандартное продление сертификата " + host)
            for filename in ("fullchain.pem", "privkey.pem"):
                if not (self.files / f"etc/letsencrypt/live/{host}/{filename}").is_file():
                    raise RuntimeError("Нет файла сертификата: " + host + "/" + filename)
        if not (self.files / "var/www/megaev.ru/politika-persdan.html").is_file():
            raise RuntimeError("В копии не найдена страница политики.")
        if self.marker.exists():
            previous = json.loads(self.marker.read_text())
            if previous["stage"] != str(self.stage):
                raise RuntimeError("На сервере уже есть другая установка миграции.")
            return previous["status"]
        occupied = self.command("ss", "-ltnH", "( sport = :80 or sport = :443 or sport = :8787 or sport = :8788 )", capture_output=True, text=True)
        if occupied.stdout.strip():
            raise RuntimeError("Порты сайтов заняты. Работающие процессы не останавливались.")
        protected = ["opt/tko-node", "opt/tko-ioo", "opt/tko-mno", "etc/tko-ioo.env", "etc/tko-mno.env",
                     "var/www/megaev.ru", "var/lib/tko-ioo", "var/lib/tko-mno", "home/tko-deploy", "var/lib/mno-deploy",
                     "etc/nginx/conf.d/megaev-sites.conf", "etc/sudoers.d/tko-ioo-deploy", "etc/sudoers.d/mno-deploy",
                     "usr/local/sbin/tko-ioo-deploy", "usr/local/sbin/mno-deploy"]
        protected += [f"etc/systemd/system/{name}.service" for name in SERVICES]
        protected += [f"etc/letsencrypt/{kind}/{host}" for host in HOSTS for kind in ("live", "archive")]
        protected += [f"etc/letsencrypt/renewal/{host}.conf" for host in HOSTS]
        for relative in protected:
            path = self.live(relative)
            if path.exists() or path.is_symlink():
                raise RuntimeError("Существующий путь не перезаписан: " + str(path))
        return None

    def status(self, value):
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps({"stage": str(self.stage), "status": value}))
        self.marker.chmod(0o600)

    def copy_tree(self, relative, preserve=False):
        source, target = self.files / relative, self.live(relative)
        if not source.exists():
            return
        if preserve and target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir(mode=0o700, exist_ok=True)
        shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)

    def copy_file(self, relative, mode, preserve=False):
        target = self.live(relative)
        if not (preserve and target.exists()):
            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
            with os.fdopen(descriptor, "wb") as output, (self.files / relative).open("rb") as source:
                os.fchmod(output.fileno(), mode)
                shutil.copyfileobj(source, output)
        target.chmod(mode)

    def readable_code_directories(self, relative, hidden=False):
        # tarfile data-filter intentionally discards source directory modes.
        target = self.live(relative)
        target.chmod(0o755)
        for path in target.rglob("*"):
            if path.is_symlink() or not path.is_dir():
                continue
            if hidden or not any(part.startswith(".") for part in path.relative_to(target).parts):
                path.chmod(0o755)

    def user(self, name, home, shell, system=True):
        found = self.run(["getent", "passwd", name], capture_output=True, text=True)
        if found.returncode == 0:
            if found.stdout.strip().split(":")[5] != home:
                raise RuntimeError("У пользователя " + name + " другой домашний каталог.")
            return
        args = ["useradd", "--user-group", "--home-dir", home, "--shell", shell]
        if system:
            args.append("--system")
        self.command(*args, name)

    def own(self, relative, owner, recursive=False):
        self.command("chown", *( ["-R", "-h"] if recursive else []), owner, self.live(relative))

    def copy_accounts(self):
        source = self.files / "etc/letsencrypt/accounts"
        target = self.live("etc/letsencrypt/accounts")
        if target.is_symlink():
            raise RuntimeError("Каталог учётных записей Certbot является ссылкой.")
        for path in source.rglob("*"):
            existing = target / path.relative_to(source)
            if existing.is_symlink():
                raise RuntimeError("Ссылка в существующих данных Certbot: " + str(existing))
            if existing.exists() and path.is_file():
                if not existing.is_file() or existing.read_bytes() != path.read_bytes():
                    raise RuntimeError("Учётная запись Certbot уже существует с другими данными.")
        self.copy_tree("etc/letsencrypt/accounts")

    def install(self):
        previous = self.preflight()
        if previous == "ready":
            self.verify()
            print("Сайты уже установлены; настройки и данные повторно не копировались.")
            return
        self.status("installing")
        try:
            print("Устанавливаю Nginx и Certbot без перезапуска VPN…", flush=True)
            apt_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "l"}
            self.command("apt-get", "update", env=apt_env)
            self.command("apt-get", "install", "-y", "--no-install-recommends", "nginx", "certbot", "git", "curl", "sudo", env=apt_env)
            for args in [("tko", "/opt/tko-ioo", "/usr/sbin/nologin"),
                         ("tko-mno", "/var/lib/tko-mno", "/usr/sbin/nologin"),
                         ("tko-deploy", "/home/tko-deploy", "/bin/bash"),
                         ("mno-deploy", "/var/lib/mno-deploy", "/bin/sh")]:
                self.user(*args)
            for relative in ("opt/tko-node", "opt/tko-ioo", "opt/tko-mno", "var/www/megaev.ru"):
                self.copy_tree(relative)
            self.readable_code_directories("opt/tko-node", hidden=True)
            self.readable_code_directories("opt/tko-ioo")
            self.readable_code_directories("opt/tko-mno")
            self.command(self.live("opt/tko-node/bin/node"), "--version")
            self.own("opt/tko-ioo", "tko-deploy:tko-deploy", recursive=True)
            self.own("opt/tko-mno", "root:root", recursive=True)
            public = self.live("var/www/megaev.ru")
            public.chmod(0o755)
            for path in public.rglob("*"):
                if path.is_symlink() or any(part.startswith(".") for part in path.relative_to(public).parts):
                    continue
                path.chmod(0o755 if path.is_dir() else 0o644)
            for name, (user, _, _, _) in SERVICES.items():
                relative = f"var/lib/{name}"
                self.copy_tree(relative, preserve=True)
                self.live(relative).mkdir(parents=True, exist_ok=True)
                self.live(relative).chmod(0o700)
                self.own(relative, f"{user}:{user}", recursive=True)
                self.copy_file(f"etc/{name}.env", 0o600 if name == "tko-ioo" else 0o640, preserve=True)
                self.own(f"etc/{name}.env", "root:root" if name == "tko-ioo" else "root:tko-mno")
                self.copy_file(f"etc/systemd/system/{name}.service", 0o644)
            for home in ("home/tko-deploy", "var/lib/mno-deploy"):
                self.live(home).mkdir(parents=True, exist_ok=True)
                self.live(home).chmod(0o755)
                self.copy_file(home + "/.ssh/authorized_keys", 0o644)
                self.live(home + "/.ssh").chmod(0o755)
                self.own(home, "root:root", recursive=True)
            lock = self.live("home/tko-deploy/deploy.lock")
            lock.touch(exist_ok=True)
            lock.chmod(0o600)
            self.own("home/tko-deploy/deploy.lock", "tko-deploy:tko-deploy")
            for script, mode in (("tko-ioo-deploy", 0o755), ("mno-deploy", 0o750)):
                self.copy_file("usr/local/sbin/" + script, mode)
                self.command("visudo", "-cf", self.files / ("etc/sudoers.d/" + script))
                self.copy_file("etc/sudoers.d/" + script, 0o440)
            for host in HOSTS:
                self.copy_tree(f"etc/letsencrypt/archive/{host}")
                self.copy_tree(f"etc/letsencrypt/live/{host}")
                self.copy_file(f"etc/letsencrypt/renewal/{host}.conf", 0o600)
            self.copy_accounts()
            for relative in ("var/www/letsencrypt", "var/www/letsencrypt/.well-known",
                             "var/www/letsencrypt/.well-known/acme-challenge"):
                directory = self.live(relative)
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o755)
            probe = self.live("var/www/letsencrypt/.well-known/acme-challenge/megaev-migration-check")
            probe.write_text("megaev-webroot-ok")
            probe.chmod(0o644)
            config = self.live("etc/nginx/conf.d/megaev-sites.conf")
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(NGINX_CONFIG)
            config.chmod(0o644)
            hook = self.live("etc/letsencrypt/renewal-hooks/deploy/megaev-nginx-reload")
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text("#!/bin/sh\n/usr/sbin/nginx -t && /usr/bin/systemctl reload nginx\n")
            hook.chmod(0o755)
            self.command("nginx", "-t")
            self.command("systemctl", "daemon-reload")
            self.command("systemctl", "enable", "tko-ioo.service", "tko-mno.service", "nginx.service")
            self.command("systemctl", "restart", "tko-ioo.service", "tko-mno.service")
            self.command("systemctl", "reload-or-restart", "nginx.service")
            self.verify()
            self.status("ready")
        except Exception:
            self.status("failed")
            raise
        print("Установка завершена. HTTPS проверен локально; DNS не менялся.")

    def fetch(self, host, path):
        result = self.run(["curl", "--fail", "--silent", "--show-error", "--noproxy", "*",
            "--connect-timeout", "3", "--max-time", "8", "--resolve", host + ":443:127.0.0.1",
            "https://" + host + path], capture_output=True)
        return result

    def verify(self):
        expected = (self.live("var/www/megaev.ru/politika-persdan.html")).read_bytes()
        for host, path in [("megaev.ru", "/politika-persdan"), ("ioo.megaev.ru", "/healthz"), ("mno.megaev.ru", "/healthz")]:
            for attempt in range(30):
                result = self.fetch(host, path)
                if result.returncode == 0:
                    if host == "megaev.ru":
                        valid = result.stdout == expected
                    else:
                        try:
                            valid = json.loads(result.stdout).get("status") == "ok"
                        except (ValueError, AttributeError):
                            valid = False
                    if valid:
                        break
                if attempt == 29:
                    raise RuntimeError("HTTPS не прошёл проверку: " + host + ". " + result.stderr.decode(errors="replace")[-500:])
                self.sleep(1)
            print("HTTPS OK: " + host)
        runtime = self.fetch("ioo.megaev.ru", "/js/runtime-config.js")
        if runtime.returncode or not re.search(rb"serverMode[^\n]*true", runtime.stdout):
            raise RuntimeError("Не подтверждён серверный режим ИОО.")
        config = self.fetch("mno.megaev.ru", "/api/config")
        if config.returncode or not json.loads(config.stdout).get("aiReady"):
            raise RuntimeError("Не подтверждена настройка API МНО.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Установщик запускается от root на новом VPS.")
    os.umask(0o077)
    stage = Path(args.stage)
    if not re.fullmatch(r"/root/megaev-import\.[A-Za-z0-9]+", str(stage)) or stage.is_symlink():
        raise SystemExit("Неверный путь закрытой копии.")
    try:
        Installer(stage).install()
    except Exception as error:
        print("Установка остановлена: " + str(error), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
