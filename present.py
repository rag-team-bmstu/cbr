#!/usr/bin/env python3
"""One-click presentation launcher: backend (--public) + free HTTPS tunnel + LAN fallback."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
CF_URL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+-[a-z0-9-]+\.trycloudflare\.com\b", re.IGNORECASE)
LHR_URL_RE = re.compile(r"https://(?!admin\.)[a-z0-9.-]+\.lhr\.life\b", re.IGNORECASE)
PINGGY_URL_RE = re.compile(
    r"https://(?!dashboard\.)[a-z0-9.-]+\.(?:pinggy-free\.link|pinggy\.net|pinggy\.link)\b",
    re.IGNORECASE,
)

WARMUP_QUESTIONS = (
    "В какие сроки рассматривается обращение клиента банка?",
    "Какие требования предъявляются к идентификации клиента?",
    "Что делать, если банк отказал в операции по 115-ФЗ?",
    "Как оформить ипотечные каникулы?",
    "Как подать заявление на самозапрет на кредиты?",
)


def find_free_port(preferred: int = 8000, attempts: int = 15) -> int:
    for port in range(preferred, preferred + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"Не удалось найти свободный порт в диапазоне {preferred}..{preferred + attempts - 1}.")


def detect_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def copy_to_clipboard(text: str) -> bool:
    pbcopy = shutil.which("pbcopy")
    if not pbcopy:
        return False
    try:
        subprocess.run([pbcopy], input=text, text=True, check=True, timeout=3)
        return True
    except Exception:
        return False


def read_env_value(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_file = ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, sep, raw = line.partition("=")
            if sep and key.strip() == name:
                return raw.strip().strip("\"'")
    return ""


def wait_for_health(url: str, timeout: float = 90.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            req = Request(
                f"{url.rstrip('/')}/api/health",
                headers={"User-Agent": "CBR-Demo-Check/1.0", "X-Pinggy-No-Screen": "1"},
            )
            with urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
        time.sleep(0.8)
    return None


def start_tunnel(provider: str, port: int, *, on_rotate=None) -> tuple[subprocess.Popen, str | None, str]:
    """Start a free HTTPS tunnel and return (process, public_url, provider_label)."""
    if provider == "cloudflare":
        binary = shutil.which("cloudflared") or (
            "/opt/homebrew/bin/cloudflared" if Path("/opt/homebrew/bin/cloudflared").is_file() else None
        )
        if not binary:
            raise RuntimeError("cloudflared не найден")
        cmd = [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
        pattern = CF_URL_RE
        label = "Cloudflare Quick Tunnel (бесплатно, HTTPS)"
    elif provider == "localhost.run":
        cmd = [
            "ssh", "-T",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=30",
            "-R", f"80:127.0.0.1:{port}",
            "nokey@localhost.run",
        ]
        pattern = LHR_URL_RE
        label = "localhost.run SSH Tunnel (бесплатно, HTTPS)"
    elif provider == "pinggy":
        cmd = [
            "ssh", "-T", "-p", "443",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=30",
            "-R", f"0:127.0.0.1:{port}",
            "a.pinggy.io",
        ]
        pattern = PINGGY_URL_RE
        label = "Pinggy HTTPS Tunnel (порт 443, бесплатно)"
    else:
        raise ValueError(f"Неизвестный провайдер туннеля: {provider}")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    found_url: list[str] = []
    ready_event = threading.Event()

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            match = pattern.search(line)
            if not match:
                continue
            url = match.group(0)
            if not found_url:
                found_url.append(url)
                ready_event.set()
            elif url != found_url[-1]:
                found_url.append(url)
                if on_rotate is not None:
                    threading.Thread(target=on_rotate, args=(url,), daemon=True).start()

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    ready_event.wait(timeout=18.0)

    if found_url:
        return proc, found_url[0], label

    proc.terminate()
    try:
        proc.wait(timeout=3)
    except Exception:
        proc.kill()
    return proc, None, label


def sync_vercel_config(public_url: str) -> bool:
    """Temporarily write current tunnel URL into frontend/config.js, deploy to Vercel, then restore clean file."""
    frontend_dir = ROOT / "frontend"
    vercel_dir = frontend_dir / ".vercel"
    if not vercel_dir.is_dir():
        return False
    npx = shutil.which("npx")
    if not npx:
        return False
    config_path = frontend_dir / "config.js"
    original = config_path.read_text(encoding="utf-8") if config_path.is_file() else None
    config_path.write_text(
        "// Auto-synced by present.py for Vercel production deployment.\n"
        f"window.APP_CONFIG = {{\n    apiBase: {json.dumps(public_url)},\n}};\n",
        encoding="utf-8",
    )
    print("  Обновляю адрес сервера в Vercel (config.js)...", flush=True)
    try:
        proc = subprocess.run(
            [npx, "vercel", "--prod", "--yes"],
            cwd=str(frontend_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        if original is not None:
            config_path.write_text(original, encoding="utf-8")
    if proc.returncode == 0:
        print("  Vercel обновлён — короткая ссылка готова без параметра ?api=!", flush=True)
        return True
    print("  Не удалось обновить Vercel автоматически — используйте ссылку с ?api= ниже.", flush=True)
    return False


def warmup_cache(base_url: str) -> None:
    print("\nПрогрев резервного кэша ответов для примеров показа...", flush=True)
    for idx, q in enumerate(WARMUP_QUESTIONS, 1):
        body = json.dumps({"question": q, "saveHistory": False}, ensure_ascii=False).encode("utf-8")
        req = Request(
            f"{base_url}/api/search",
            data=body,
            headers={"Content-Type": "application/json", "Origin": base_url},
            method="POST",
        )
        try:
            with urlopen(req, timeout=50) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                print(f"  [{idx}/{len(WARMUP_QUESTIONS)}] {data.get('status')} — {q}", flush=True)
        except Exception as exc:
            print(f"  [{idx}/{len(WARMUP_QUESTIONS)}] пропуск ({exc}) — {q}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Запуск показа сайта для чужого компьютера с телевизором.")
    parser.add_argument("--port", type=int, default=8000, help="предпочитаемый порт (по умолчанию 8000)")
    parser.add_argument(
        "--tunnel",
        choices=("auto", "cloudflare", "localhost.run", "pinggy", "none"),
        default="auto",
        help="провайдер бесплатного HTTPS-туннеля (по умолчанию auto)",
    )
    parser.add_argument(
        "--warmup",
        action="store_true",
        help="заранее прогреть резервный кэш ответов для 5 примеров запросов",
    )
    parser.add_argument(
        "--vercel",
        default=None,
        help="адрес фронтенда на Vercel (например https://cbr-nirs.vercel.app); можно также задать VERCEL_URL в .env",
    )
    parser.add_argument(
        "--no-vercel-sync",
        action="store_true",
        help="не обновлять frontend/config.js на Vercel автоматически",
    )
    args = parser.parse_args()

    vercel_url = (args.vercel if args.vercel is not None else read_env_value("VERCEL_URL")).strip().rstrip("/")

    venv_python = ROOT / ".venv" / "bin" / "python"
    python_exe = str(venv_python) if venv_python.is_file() else sys.executable
    port = find_free_port(args.port)

    children: list[subprocess.Popen] = []

    def cleanup(*_args) -> None:
        print("\nОстанавливаю сервер и туннель...", flush=True)
        for proc in reversed(children):
            if proc.poll() is None:
                proc.terminate()
        for proc in reversed(children):
            try:
                proc.wait(timeout=4)
            except Exception:
                proc.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    # Keep macOS awake during the presentation
    caffeinate = shutil.which("caffeinate")
    if caffeinate:
        caff_proc = subprocess.Popen([caffeinate, "-i", "-w", str(os.getpid())])
        children.append(caff_proc)

    print("=" * 68, flush=True)
    print("  Запуск RAG-системы для показа на другом компьютере / телевизоре", flush=True)
    print("=" * 68, flush=True)

    server_proc = subprocess.Popen(
        [python_exe, "-m", "backend", "--public", "--host", "0.0.0.0", "--port", str(port)],
        cwd=str(ROOT),
    )
    children.append(server_proc)

    local_url = f"http://127.0.0.1:{port}"
    health = wait_for_health(local_url, timeout=90.0)
    if not health:
        print("Ошибка: локальный сервер не запустился вовремя.", flush=True)
        cleanup()

    if args.warmup:
        warmup_cache(local_url)

    public_url: str | None = None
    tunnel_proc: subprocess.Popen | None = None
    tunnel_label = "не используется"

    if args.tunnel != "none":
        if args.tunnel == "auto":
            # Cross-origin Vercel mode needs clean CORS OPTIONS preflights (no Pinggy splash page)
            providers = (
                ["localhost.run", "cloudflare", "pinggy"]
                if vercel_url
                else ["pinggy", "localhost.run", "cloudflare"]
            )
        else:
            providers = [args.tunnel]
        def handle_rotate(new_url: str) -> None:
            print(f"\n[Туннель] Адрес обновился -> {new_url}", flush=True)
            if vercel_url and not args.no_vercel_sync:
                try:
                    sync_vercel_config(new_url)
                except Exception:
                    pass

        for prov in providers:
            print(f"\nПоднимаю бесплатный HTTPS-туннель ({prov})...", flush=True)
            try:
                t_proc, url, label = start_tunnel(prov, port, on_rotate=handle_rotate)
            except Exception as exc:
                print(f"  Не удалось запустить {prov}: {exc}", flush=True)
                continue
            if url:
                print(f"  Туннель получен: {url} — проверяю доступность снаружи...", flush=True)
                verified = wait_for_health(url, timeout=16.0)
                if verified and verified.get("ok") and t_proc.poll() is None:
                    children.append(t_proc)
                    tunnel_proc = t_proc
                    public_url = url
                    tunnel_label = label
                    print("  Внешняя проверка пройдена (HTTP 200 OK)!", flush=True)
                    break
                print(f"  Туннель {prov} не прошёл внешнюю проверку, пробую следующий...", flush=True)
                t_proc.terminate()
                try:
                    t_proc.wait(timeout=3)
                except Exception:
                    t_proc.kill()
                continue
            print(f"  Провайдер {prov} не выдал ссылку, пробую следующий...", flush=True)

    lan_ip = detect_lan_ip()
    vercel_synced = False
    if vercel_url and public_url and not args.no_vercel_sync:
        try:
            vercel_synced = sync_vercel_config(public_url)
        except Exception:
            vercel_synced = False

    vercel_magic_url = (
        f"{vercel_url}/"
        if (vercel_url and public_url and vercel_synced)
        else (f"{vercel_url}/?api={quote(public_url, safe='')}" if (vercel_url and public_url) else None)
    )
    preferred_link = vercel_magic_url or public_url
    copied = copy_to_clipboard(preferred_link) if preferred_link else False

    print("\n" + "=" * 68, flush=True)
    print("  ГОТОВО К ПОКАЗУ!", flush=True)
    print("=" * 68, flush=True)
    if vercel_magic_url:
        print("  КОРОТКАЯ ССЫЛКА НА VERCEL (открыть на чужом ПК с ТВ):", flush=True)
        print(f"  >>>  {vercel_magic_url}  <<<", flush=True)
        if copied:
            print("  (Ссылка уже скопирована в буфер обмена — просто вставьте в Telegram / браузер!)", flush=True)
        if not vercel_synced:
            print(f"  После открытия в адресной строке останется чистый адрес: {vercel_url}/", flush=True)
        print(f"\n  Прямая ссылка API-туннеля ({tunnel_label}):", flush=True)
        print(f"  {public_url}", flush=True)
    elif public_url:
        print("  ПУБЛИЧНАЯ HTTPS-ССЫЛКА (открыть на чужом ПК с ТВ):", flush=True)
        print(f"  >>>  {public_url}  <<<", flush=True)
        if copied:
            print("  (Ссылка уже скопирована в буфер обмена — просто вставьте в Telegram / браузер!)", flush=True)
        print(f"  Туннель: {tunnel_label}", flush=True)
        print("  Если фронтенд на Vercel: откройте https://<ваш-сайт>.vercel.app/?api=" + public_url, flush=True)
        print("  (Или добавьте VERCEL_URL=https://<ваш-сайт>.vercel.app в .env — ссылка соберётся сама.)", flush=True)
        if "pinggy" in tunnel_label.lower():
            print("  Подсказка: при прямом открытии ссылки Pinggy нажмите «Enter Site» (через Vercel этого экрана нет).", flush=True)
    else:
        print("  Внешний туннель не поднят — используйте адрес в локальной сети ниже.", flush=True)
    if lan_ip:
        print(f"\n  РЕЗЕРВ В ОДНОЙ WI-FI СЕТИ / ТОЧКЕ ДОСТУПА ТЕЛЕФОНА:", flush=True)
        print(f"  http://{lan_ip}:{port}", flush=True)
    print(f"\n  Локально на этом Mac:  {local_url}", flush=True)
    print(f"  Корпус: {health.get('documents', 0)} документов · OCR: Apple Vision · LLM: {health.get('model')}", flush=True)
    print("\n  Не закрывайте это окно до конца выступления. Для остановки нажмите Ctrl+C.", flush=True)
    print("=" * 68 + "\n", flush=True)

    try:
        while True:
            if server_proc.poll() is not None:
                print("Сервер неожиданно остановился.", flush=True)
                break
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                print("Внимание: процесс туннеля завершился. Перезапустите present.py для новой ссылки.", flush=True)
                tunnel_proc = None
            time.sleep(1.0)
    finally:
        cleanup()


if __name__ == "__main__":
    main()
