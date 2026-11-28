import base64
import ctypes
import io
import json
import mimetypes
import os
import shutil
import string
import subprocess
import sys
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote, unquote, urlparse

try:
    import webview
    from PIL import Image, ImageDraw
    from send2trash import send2trash
except ImportError as exc:
    raise SystemExit(
        f"Не установлена библиотека: {exc.name}\n"
        "Установи зависимости командой:\n"
        "pip install pywebview pillow send2trash"
    )


# =====================================================================
# 1. ГЕНЕРАЦИЯ ПИКСЕЛЬНОЙ ИКОНКИ ПРИЛОЖЕНИЯ (.ICO / .PNG)
# =====================================================================

def get_app_data_dir() -> Path:
    """Возвращает портативную папку рядом с .exe на Windows или ~/.config/fileswipe на Linux/macOS."""
    if os.name == "nt":
        return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
    cfg_dir = Path.home() / ".config" / "fileswipe"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir


def ensure_app_icon() -> Path:
    """Создаёт пиксельную иконку приложения (.ico для Windows, .png для Linux/macOS)."""
    base_dir = get_app_data_dir()
    ext = "ico" if os.name == "nt" else "png"
    icon_path = base_dir / f"fileswipe.{ext}"
    if icon_path.exists():
        return icon_path

    size = 16
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    draw.rectangle([1, 2, 14, 14], fill="#1a1726", outline="#59517a")
    draw.rectangle([3, 4, 7, 5], fill="#f6b93b")
    draw.rectangle([3, 5, 12, 12], fill="#f6b93b")
    for px, py in [(6, 8), (7, 9), (8, 8), (9, 7), (10, 6)]:
        img.putpixel((px, py), (120, 224, 143, 255))

    icon_large = img.resize((128, 128), resample=Image.Resampling.NEAREST)
    if os.name == "nt":
        icon_large.save(icon_path, format="ICO", sizes=[(16, 16), (32, 32), (64, 64), (128, 128)])
    else:
        icon_large.save(icon_path, format="PNG")
    return icon_path


# =====================================================================
# 2. КОНСТАНТЫ БЕЗОПАСНОСТИ И ФИЛЬТРАЦИИ ДИСКОВ
# =====================================================================

IGNORED_DIRS = {
    "$recycle.bin",
    ".fileswipe_trash",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "steamlibrary",
    "steam",
    "epic games",
    "riot games",
    "origin games",
    "xboxgames",
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "recovery",
    "perflogs",
    "msocache",
    "all users",
    "default",
    "default user",
    "public",
    "snap",
    "proc",
    "sys",
    "dev",
    "run",
    "boot",
    "etc",
    "usr",
    "var",
    "lib",
    "lib64",
    "tmp",
    "temp",
    "logs",
    "lost+found",
    "nvidia",
    "dxcache",
    "d3dscache",
    "shadercache",
    "glcache",
    "gpucache",
    "code cache",
    "crashpad",
    "fileswipe",
    ".vscode",
    ".idea",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}
EXEC_ARCHIVE_EXTS = {".exe", ".msi", ".zip", ".rar", ".7z", ".iso", ".tar", ".gz"}
SAFE_DIRECT_OPEN_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | {".pdf", ".txt", ".md"}

IGNORED_FILES = {
    "desktop.ini",
    "thumbs.db",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
    "dumpstack.log.tmp",
    "bootmgr",
    "bootnxt",
    "ntuser.dat",
    "ntuser.ini",
    "usrclass.dat",
    "fileswipe_state.json",
    "fileswipe.ico",
    "fileswipe.png",
    "fileswipe.exe",
    "fileswipe.spec",
    "file_swipe.py",
    "file_swipe.pyw",
}

IGNORED_SYSTEM_EXTS = {
    ".sys",
    ".dat",
    ".dll",
    ".drv",
    ".ocx",
    ".tmp",
    ".etl",
    ".regtrans-ms",
    ".blf",
    ".dxcache",
    ".nvph",
    ".toc",
    ".pkg",
    ".pyz",
    ".spec",
}

TIME_WINDOWS = {
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
    "14d": 14 * 24 * 3600,
    "30d": 30 * 24 * 3600,
}


# =====================================================================
# 3. API ДЛЯ ВЗАИМОДЕЙСТВИЯ ИНТЕРФЕЙСА С ОС И ДИСКАМИ
# =====================================================================

class FileSwipeAPI:
    def __init__(self, media_port: int = 0):
        self._window: Optional[webview.Window] = None
        self._media_port = media_port
        self._staged_trash: Dict[str, Dict[str, str]] = {}
        self._state_path = get_app_data_dir() / "fileswipe_state.json"
        self._scan_cache: Dict[str, tuple] = {}

    def load_state(self) -> Dict:
        """Загружает сохранённый прогресс (оставленные файлы, XP, очищенный объём, избранные папки)."""
        default_state = {
            "keptPaths": [],
            "customDirs": [],
            "xpPoints": 0,
            "freedMB": 0.0,
            "sortedCount": 0,
            "lang": "ru",
            "sfxEnabled": True,
        }
        try:
            if self._state_path.exists():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                default_state.update(data)
        except Exception:
            pass
        return default_state

    def save_state(self, state: Dict) -> bool:
        """Сохраняет прогресс пользователя на диск."""
        try:
            kept = [p for p in state.get("keptPaths", []) if Path(p).exists()]
            custom_dirs = [d for d in state.get("customDirs", []) if Path(d).exists()]
            payload = {
                "keptPaths": kept[-5000:],
                "customDirs": custom_dirs[-12:],
                "xpPoints": int(state.get("xpPoints", 0)),
                "freedMB": round(float(state.get("freedMB", 0.0)), 2),
                "sortedCount": int(state.get("sortedCount", 0)),
                "lang": state.get("lang", "ru"),
                "sfxEnabled": bool(state.get("sfxEnabled", True)),
            }
            self._state_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return True
        except Exception:
            return False

    def set_window(self, window: webview.Window):
        self._window = window

    def flush_staged_trash(self):
        """При закрытии окна переносит все неподтверждённые удаления в системную Корзину."""
        for item_id, meta in list(self._staged_trash.items()):
            staged_path = Path(meta["staged"])
            if staged_path.exists():
                try:
                    restore_temp = staged_path.parent / meta["name"]
                    target_to_trash = staged_path
                    if not restore_temp.exists():
                        staged_path.rename(restore_temp)
                        target_to_trash = restore_temp
                    try:
                        send2trash(str(target_to_trash))
                    except Exception:
                        if os.name != "nt":
                            linux_trash = Path.home() / ".local" / "share" / "Trash" / "files"
                            linux_trash.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(target_to_trash), str(linux_trash / target_to_trash.name))
                except Exception:
                    pass
        self._staged_trash.clear()

    def get_drives(self) -> List[Dict[str, str]]:
        """Считывает все подключённые диски Windows или разделы/точки монтирования Linux."""
        drives: List[Dict[str, str]] = []

        if os.name == "nt":
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for idx, letter in enumerate(string.ascii_uppercase):
                if not (bitmask & (1 << idx)):
                    continue
                root_path = f"{letter}:\\"
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(root_path)
                if drive_type not in (2, 3):
                    continue

                vol_name_buf = ctypes.create_unicode_buffer(1024)
                ctypes.windll.kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root_path),
                    vol_name_buf,
                    ctypes.sizeof(vol_name_buf),
                    None,
                    None,
                    None,
                    None,
                    0,
                )
                label = vol_name_buf.value.strip() or ("Система" if letter == "C" else "Локальный диск")

                try:
                    usage = shutil.disk_usage(root_path)
                    free_gb = f"{usage.free / (1024 ** 3):.0f} GB"
                except OSError:
                    free_gb = "-- GB"

                drives.append({
                    "letter": letter,
                    "root": root_path,
                    "label": label,
                    "free": free_gb,
                })
        else:
            seen_roots = set()
            home_path = Path.home()
            try:
                usage = shutil.disk_usage(home_path)
                home_free = f"{usage.free / (1024 ** 3):.0f} GB"
            except OSError:
                home_free = "-- GB"

            drives.append({
                "letter": "HOME",
                "root": str(home_path),
                "label": f"Home ({home_path.name})",
                "free": home_free,
            })
            seen_roots.add(str(home_path))

            mounts_file = Path("/proc/mounts")
            if mounts_file.exists():
                try:
                    for line in mounts_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                        parts = line.split()
                        if len(parts) < 3:
                            continue
                        device, mount_point, fs_type = parts[0], parts[1].replace("\\040", " "), parts[2]
                        if not device.startswith("/dev/") or fs_type in {"squashfs", "tmpfs", "devtmpfs", "overlay"}:
                            continue
                        if mount_point in seen_roots or not (
                            mount_point.startswith(("/mnt/", "/media/", "/run/media/", "/Volumes/"))
                        ):
                            continue
                        mp = Path(mount_point)
                        if mp.exists():
                            try:
                                usage = shutil.disk_usage(mp)
                                free_gb = f"{usage.free / (1024 ** 3):.0f} GB"
                            except OSError:
                                free_gb = "-- GB"
                            drives.append({
                                "letter": mp.name[:6].upper(),
                                "root": str(mp),
                                "label": mp.name,
                                "free": free_gb,
                            })
                            seen_roots.add(str(mp))
                except Exception:
                    pass

        return drives

    def scan_drive(
        self,
        drive_root: str,
        time_filter: str = "7d",
        type_filter: str = "all",
        sort_by: str = "new",
        limit: int = 120,
        force_refresh: bool = False,
    ) -> List[Dict]:
        """Молниеносно сканирует выбранный диск и кэширует снимок на 20 сек для мгновенного переключения фильтров."""
        root = Path(drive_root)
        if not root.exists():
            return []

        now = time.time()
        cache_entry = self._scan_cache.get(drive_root)
        if not force_refresh and cache_entry and (now - cache_entry[0]) < 20.0:
            raw_items = cache_entry[1]
        else:
            raw_items = self._collect_drive_items(root, now)
            self._scan_cache[drive_root] = (now, raw_items)

        max_age = TIME_WINDOWS.get(time_filter)
        filtered: List[Dict] = []

        for item in raw_items:
            if not Path(item["fullPath"]).exists():
                continue
            if type_filter == "img" and item["kind"] != "img":
                continue
            if type_filter == "vid" and item["kind"] != "vid":
                continue
            if type_filter == "aud" and item["kind"] != "aud":
                continue
            if type_filter == "bin" and item["kind"] not in ("exe", "zip"):
                continue

            age_sec = max(0, int(now - item["mtime"]))
            if max_age is not None and age_sec > max_age:
                continue

            entry_copy = dict(item)
            entry_copy["ageSec"] = age_sec
            filtered.append(entry_copy)

        if sort_by == "big":
            filtered.sort(key=lambda x: x["sizeBytes"], reverse=True)
        elif sort_by == "small":
            filtered.sort(key=lambda x: x["sizeBytes"], reverse=False)
        elif sort_by == "old":
            filtered.sort(key=lambda x: x["mtime"], reverse=False)
        else:
            filtered.sort(key=lambda x: x["mtime"], reverse=True)
        return filtered[:limit]

    def _collect_drive_items(self, root: Path, now: float) -> List[Dict]:
        """Собирает срез пользовательских файлов с диска за доли секунды."""
        results: List[Dict] = []
        self_exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(__file__).resolve()

        scan_roots = [root]
        is_system_drive = (
            os.name == "nt"
            and root.drive.upper() == os.environ.get("SystemDrive", "C:").upper()
            and root == Path(root.anchor)
        )
        if is_system_drive:
            user_home = Path.home()
            if user_home.exists():
                scan_roots = [user_home]

        for start_root in scan_roots:
            base_depth = len(start_root.parts)
            max_depth = base_depth + (4 if is_system_drive else 3)
            stack = [start_root]
            deadline = time.monotonic() + 0.55

            while stack and time.monotonic() < deadline and len(results) < 2500:
                cur_path = stack.pop()
                depth = len(cur_path.parts)
                can_descend = depth < max_depth

                try:
                    entries = os.scandir(cur_path)
                except OSError:
                    continue

                with entries:
                    for entry in entries:
                        name = entry.name
                        name_lower = name.lower()
                        if name.startswith((".", "~$")):
                            continue

                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if can_descend and name_lower not in IGNORED_DIRS:
                                    stack.append(Path(entry.path))
                                continue

                            if not entry.is_file(follow_symlinks=False):
                                continue
                        except OSError:
                            continue

                        if name_lower.startswith("ntuser.") or name_lower in IGNORED_FILES:
                            continue

                        if getattr(sys, "frozen", False) and Path(entry.path).resolve() == self_exe:
                            continue

                        dot_idx = name_lower.rfind(".")
                        ext = name_lower[dot_idx:] if dot_idx != -1 else ""
                        if ext in IGNORED_SYSTEM_EXTS:
                            continue

                        try:
                            stat = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue

                        if stat.st_size == 0:
                            continue

                        if os.name == "nt" and (getattr(stat, "st_file_attributes", 0) & 0x4):
                            continue

                        kind = self._classify_kind(ext)
                        results.append({
                            "fullPath": entry.path,
                            "dirPath": str(cur_path),
                            "name": name,
                            "ext": ext.lstrip(".").upper() or "FILE",
                            "sizeBytes": stat.st_size,
                            "sizeMB": round(stat.st_size / (1024 * 1024), 2),
                            "mtime": stat.st_mtime,
                            "ageSec": int(max(0, now - stat.st_mtime)),
                            "kind": kind,
                        })

        return results

    def get_image_preview(self, file_path: str) -> Optional[str]:
        """Возвращает чёткое превью картинки высокого разрешения в формате base64 data-URL."""
        try:
            p = Path(file_path)
            if not p.exists() or p.suffix.lower() not in IMAGE_EXTS:
                return None
            with Image.open(p) as img:
                img = img.convert("RGB")
                img.thumbnail((1600, 1000), resample=Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=86)
                encoded = base64.b64encode(buf.getvalue()).decode("ascii")
                return f"data:image/jpeg;base64,{encoded}"
        except Exception:
            return None

    def get_media_url(self, file_path: str) -> Optional[str]:
        """Возвращает локальный HTTP-адрес для воспроизведения видео или аудио прямо в карточке."""
        if not self._media_port:
            return None
        p = Path(file_path)
        if not p.exists() or p.suffix.lower() not in (VIDEO_EXTS | AUDIO_EXTS):
            return None
        return f"http://127.0.0.1:{self._media_port}/media?path={quote(str(p))}"

    def open_file_native(self, file_path: str) -> Dict[str, str]:
        """Открывает медиа/документы напрямую, а остальные файлы выделяет в Проводнике."""
        try:
            p = Path(file_path)
            if not p.exists():
                return {"ok": False, "error": "Файл не найден"}
            reveal_in_explorer = p.suffix.lower() not in SAFE_DIRECT_OPEN_EXTS
            if os.name == "nt":
                if reveal_in_explorer:
                    subprocess.Popen(["explorer", "/select,", str(p)])
                else:
                    os.startfile(str(p))
            elif sys.platform == "darwin":
                if reveal_in_explorer:
                    subprocess.Popen(["open", "-R", str(p)])
                else:
                    subprocess.Popen(["open", str(p)])
            else:
                clean_env = os.environ.copy()
                if "LD_LIBRARY_PATH_ORIG" in clean_env:
                    clean_env["LD_LIBRARY_PATH"] = clean_env["LD_LIBRARY_PATH_ORIG"]
                else:
                    clean_env.pop("LD_LIBRARY_PATH", None)
                for k in list(clean_env.keys()):
                    if k.startswith(("QT_", "QML", "_MEI", "PYINSTALLER")):
                        clean_env.pop(k, None)
                if reveal_in_explorer:
                    uri = p.resolve().as_uri()
                    res = subprocess.run(
                        [
                            "dbus-send", "--session", "--print-reply",
                            "--dest=org.freedesktop.FileManager1",
                            "/org/freedesktop/FileManager1",
                            "org.freedesktop.FileManager1.ShowItems",
                            f"array:string:{uri}", "string:"
                        ],
                        env=clean_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    if res.returncode != 0:
                        subprocess.Popen(["xdg-open", str(p.parent)], env=clean_env)
                else:
                    subprocess.Popen(["xdg-open", str(p)], env=clean_env)
            return {"ok": True, "revealed": reveal_in_explorer}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def trash_file(self, file_path: str) -> Dict[str, str]:
        """Переносит файл в быстрый карантин на том же диске (чтобы работал мгновенный возврат)."""
        try:
            p = Path(file_path)
            if not p.exists():
                return {"ok": False, "error": "Файл уже перемещён или удалён"}

            if os.name == "nt" and p.anchor:
                quarantine_dir = Path(p.anchor) / ".fileswipe_trash"
            else:
                quarantine_dir = Path.home() / ".fileswipe_trash"

            try:
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    ctypes.windll.kernel32.SetFileAttributesW(str(quarantine_dir), 0x02)
            except OSError:
                quarantine_dir = Path.home() / ".fileswipe_trash"
                quarantine_dir.mkdir(parents=True, exist_ok=True)

            trash_id = uuid.uuid4().hex
            staged_path = quarantine_dir / f"{trash_id}_{p.name}"
            self._move_with_retry(p, staged_path)

            self._staged_trash[trash_id] = {
                "staged": str(staged_path),
                "original": str(p),
                "name": p.name,
            }
            return {"ok": True, "trashId": trash_id}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _move_with_retry(src: Path, dst: Path, retries: int = 8, delay: float = 0.06):
        """Повторяет перемещение с микропаузой, пока плеер освобождает дескриптор файла."""
        last_err = None
        for _ in range(retries):
            try:
                shutil.move(str(src), str(dst))
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(delay)
        if last_err:
            raise last_err

    def restore_trashed_file(self, trash_id: str) -> Dict[str, str]:
        """Мгновенно возвращает реальный файл из карантина обратно на исходное место."""
        meta = self._staged_trash.get(trash_id)
        if not meta:
            return {"ok": False, "error": "Запись в карантине не найдена"}
        try:
            staged_path = Path(meta["staged"])
            orig_path = Path(meta["original"])
            if not staged_path.exists():
                return {"ok": False, "error": "Файл в карантине отсутствует"}
            orig_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged_path), str(orig_path))
            del self._staged_trash[trash_id]
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_folder_and_move(self, file_path: str) -> Dict[str, str]:
        """Открывает нативный проводник для выбора папки на любом диске и переносит файл."""
        if not self._window:
            return {"ok": False, "error": "Окно не инициализировано"}

        try:
            src = Path(file_path)
            if not src.exists():
                return {"ok": False, "error": "Исходный файл не найден"}

            selected = self._window.create_file_dialog(
                webview.FileDialog.FOLDER,
                directory=str(src.parent),
            )
            if not selected or len(selected) == 0:
                return {"ok": False, "cancelled": True}

            dest_dir = Path(selected[0])
            return self.move_file_to_dir(file_path, str(dest_dir))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def move_file_to_dir(self, file_path: str, target_dir: str) -> Dict[str, str]:
        """Переносит файл в указанную папку (работает и между разными дисками C: -> D:)."""
        try:
            src = Path(file_path)
            dest_folder = Path(target_dir)
            dest_folder.mkdir(parents=True, exist_ok=True)

            dest_path = dest_folder / src.name
            if dest_path.exists():
                dest_path = dest_folder / f"{src.stem}_{int(time.time())}{src.suffix}"

            self._move_with_retry(src, dest_path)
            return {"ok": True, "movedTo": str(dest_path), "destDir": str(dest_folder)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def undo_move(self, current_path: str, original_path: str) -> Dict[str, str]:
        """Возвращает перенесённый файл обратно на исходное место при нажатии [НАЗАД]."""
        try:
            cur = Path(current_path)
            orig = Path(original_path)
            if cur.exists() and not orig.exists():
                shutil.move(str(cur), str(orig))
                return {"ok": True}
            return {"ok": False, "error": "Не удалось вернуть файл"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_quick_destinations(self) -> List[Dict[str, str]]:
        """Возвращает быстрые стандартные папки пользователя на Windows и Linux."""
        home = Path.home()
        presets = []
        candidates = [
            ("Документы / Documents", home / "Documents"),
            ("Изображения / Pictures", home / "Pictures"),
            ("Видео / Videos", home / "Videos"),
            ("Музыка / Music", home / "Music"),
            ("Рабочий стол / Desktop", home / "Desktop"),
        ]
        for title, path in candidates:
            if path.exists():
                presets.append({"label": str(path), "path": str(path)})
        return presets

    def select_scan_folder(self, start_dir: Optional[str] = None) -> Dict[str, str]:
        """Открывает системный диалог выбора папки для точечного сканирования на активном диске."""
        if not self._window:
            return {"ok": False, "error": "Окно не инициализировано"}
        try:
            initial_dir = Path(start_dir) if start_dir and Path(start_dir).exists() else Path.home()
            selected = self._window.create_file_dialog(
                webview.FileDialog.FOLDER,
                directory=str(initial_dir),
            )
            if not selected or len(selected) == 0:
                return {"ok": False, "cancelled": True}
            folder = Path(selected[0])
            return {
                "ok": True,
                "letter": "DIR",
                "root": str(folder),
                "label": folder.name or str(folder),
                "free": "FOLDER",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _classify_kind(ext: str) -> str:
        if ext in IMAGE_EXTS:
            return "img"
        if ext in VIDEO_EXTS:
            return "vid"
        if ext in AUDIO_EXTS:
            return "aud"
        if ext in {".exe", ".msi"}:
            return "exe"
        if ext in {".zip", ".rar", ".7z", ".tar", ".gz", ".iso"}:
            return "zip"
        return "doc"


# =====================================================================
# 3.5. ЛОКАЛЬНЫЙ МЕДИА-СЕРВЕР ДЛЯ ВИДЕО И АУДИО (HTTP RANGE)
# =====================================================================

class LocalMediaHandler(SimpleHTTPRequestHandler):
    """Отдаёт медиафайлы с диска с поддержкой HTTP Range (перемотка и стриминг)."""

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path != "/media":
            self.send_error(404)
            return

        query_parts = dict(q.split("=", 1) for q in parsed.query.split("&") if "=" in q)
        raw_path = unquote(query_parts.get("path", ""))
        file_path = Path(raw_path)

        if not raw_path or not file_path.exists() or not file_path.is_file():
            self.send_error(404)
            return

        file_size = file_path.stat().st_size
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status_code = 200

        if range_header and range_header.startswith("bytes="):
            parts = range_header.replace("bytes=", "").split("-")
            if parts[0]:
                start = int(parts[0])
            if len(parts) > 1 and parts[1]:
                end = min(int(parts[1]), file_size - 1)
            status_code = 206

        length = max(0, end - start + 1)
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status_code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        try:
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def start_media_server() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalMediaHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return port


# =====================================================================
# 4. ПИКСЕЛЬНЫЙ ИНТЕРФЕЙС КЛИЕНТА (100% АВТОНОМНЫЙ ОФЛАЙН HTML/CSS/JS)
# =====================================================================

HTML_UI = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>FILESWIPE.EXE</title>
  <style>
    * {
      box-sizing: border-box;
      user-select: none;
      image-rendering: pixelated;
    }

    .smooth-media {
      image-rendering: auto !important;
    }

    body {
      margin: 0;
      background-color: #0e0c16;
      background-image:
        linear-gradient(rgba(255, 255, 255, 0.03) 1px, transparent 1px),
        linear-gradient(90deg, rgba(255, 255, 255, 0.03) 1px, transparent 1px);
      background-size: 20px 20px;
      font-family: 'Consolas', 'Courier New', monospace;
      color: #e4e2f0;
      overflow: hidden;
    }

    .pixel-font {
      font-family: 'Consolas', 'Lucida Console', 'Courier New', monospace;
      font-weight: 700;
      letter-spacing: 0.06em;
      text-transform: uppercase;
    }

    .sys-mono {
      font-family: 'Consolas', 'Segoe UI', monospace;
      letter-spacing: -0.01em;
    }

    .h-screen { height: 100vh; }
    .w-screen { width: 100vw; }
    .w-full { width: 100%; }
    .h-full { height: 100%; }
    .max-w-xs { max-width: 24rem; }
    .min-h-0 { min-height: 0; }
    .min-h-\[140px\] { min-height: 140px; }
    .w-2\.5 { width: 0.625rem; }
    .h-2\.5 { height: 0.625rem; }
    .w-4 { width: 1rem; }
    .h-4 { height: 1rem; }
    .w-14 { width: 3.5rem; }
    .h-14 { height: 3.5rem; }
    .w-20 { width: 5rem; }
    .flex { display: flex; }
    .inline-block { display: inline-block; }
    .hidden { display: none !important; }
    .flex-col { flex-direction: column; }
    .flex-1 { flex: 1 1 0%; }
    .shrink-0 { flex-shrink: 0; }
    .items-center { align-items: center; }
    .justify-center { justify-content: center; }
    .justify-between { justify-content: space-between; }
    .grid { display: grid; }
    .grid-cols-3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .gap-1 { gap: 0.25rem; }
    .gap-1\.5 { gap: 0.375rem; }
    .gap-2 { gap: 0.5rem; }
    .gap-2\.5 { gap: 0.625rem; }
    .gap-3 { gap: 0.75rem; }
    .p-0\.5 { padding: 0.125rem; }
    .p-1\.5 { padding: 0.375rem; }
    .p-2 { padding: 0.5rem; }
    .p-3 { padding: 0.75rem; }
    .p-4 { padding: 1rem; }
    .px-0\.5 { padding-left: 0.125rem; padding-right: 0.125rem; }
    .px-1 { padding-left: 0.25rem; padding-right: 0.25rem; }
    .px-2 { padding-left: 0.5rem; padding-right: 0.5rem; }
    .px-2\.5 { padding-left: 0.625rem; padding-right: 0.625rem; }
    .px-3 { padding-left: 0.75rem; padding-right: 0.75rem; }
    .py-0\.5 { padding-top: 0.125rem; padding-bottom: 0.125rem; }
    .py-1 { padding-top: 0.25rem; padding-bottom: 0.25rem; }
    .py-1\.5 { padding-top: 0.375rem; padding-bottom: 0.375rem; }
    .py-2 { padding-top: 0.5rem; padding-bottom: 0.5rem; }
    .py-3 { padding-top: 0.75rem; padding-bottom: 0.75rem; }
    .pb-2 { padding-bottom: 0.5rem; }
    .pt-0\.5 { padding-top: 0.125rem; }
    .mb-1\.5 { margin-bottom: 0.375rem; }
    .mb-2 { margin-bottom: 0.5rem; }
    .relative { position: relative; }
    .absolute { position: absolute; }
    .fixed { position: fixed; }
    .inset-0 { inset: 0; }
    .top-2 { top: 0.5rem; }
    .left-2 { left: 0.5rem; }
    .left-1\/2 { left: 50%; }
    .z-0 { z-index: 0; }
    .z-10 { z-index: 10; }
    .z-20 { z-index: 20; }
    .z-50 { z-index: 50; }
    .overflow-hidden { overflow: hidden; }
    .pointer-events-none { pointer-events: none; }
    .truncate { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .whitespace-nowrap { white-space: nowrap; }
    .text-left { text-align: left; }
    .text-center { text-align: center; }
    .font-bold { font-weight: 700; }
    .leading-none { line-height: 1; }
    .tracking-wider { letter-spacing: 0.08em; }
    .tracking-widest { letter-spacing: 0.14em; }
    .tracking-wide { letter-spacing: 0.05em; }
    .opacity-0 { opacity: 0; }
    .opacity-80 { opacity: 0.8; }
    .opacity-85 { opacity: 0.85; }
    .transition-opacity { transition: opacity 0.15s ease; }
    .transition-all { transition: all 0.15s ease; }
    .duration-150 { transition-duration: 150ms; }
    .object-contain { object-fit: contain; }
    .border { border-width: 1px; border-style: solid; }
    .border-2 { border-width: 2px; border-style: solid; }
    .border-b-2 { border-bottom-width: 2px; border-bottom-style: solid; }
    .border-\[\#09080f\] { border-color: #09080f; }
    .border-\[\#2d2745\] { border-color: #2d2745; }
    .border-\[\#383252\] { border-color: #383252; }
    .border-\[\#4a436b\] { border-color: #4a436b; }
    .border-\[\#4f4673\] { border-color: #4f4673; }
    .border-\[\#59517a\] { border-color: #59517a; }
    .bg-\[\#0e0c16\] { background-color: #0e0c16; }
    .bg-\[\#27233a\] { background-color: #27233a; }
    .bg-\[\#28223b\] { background-color: #28223b; }
    .bg-\[\#2b2640\] { background-color: #2b2640; }
    .bg-\[\#352f4d\] { background-color: #352f4d; }
    .bg-\[\#3c355c\] { background-color: #3c355c; }
    .bg-\[\#686de0\] { background-color: #686de0; }
    .bg-\[\#78e08f\] { background-color: #78e08f; }
    .bg-\[\#eb4d4b\] { background-color: #eb4d4b; }
    .bg-\[\#f6b93b\] { background-color: #f6b93b; }
    .bg-black\/75 { background-color: rgba(0, 0, 0, 0.78); }
    .hover\:bg-\[\#383252\]:hover { background-color: #383252; }
    .hover\:bg-\[\#453d63\]:hover { background-color: #453d63; }
    .hover\:bg-\[\#4b4372\]:hover { background-color: #4b4372; }
    .hover\:bg-\[\#7d82f2\]:hover { background-color: #7d82f2; }
    .hover\:bg-\[\#8ef0a4\]:hover { background-color: #8ef0a4; }
    .hover\:bg-\[\#ff5e5b\]:hover { background-color: #ff5e5b; }
    .text-white { color: #ffffff; }
    .text-\[\#14121d\] { color: #14121d; }
    .text-\[\#78e08f\] { color: #78e08f; }
    .text-\[\#7e779c\] { color: #7e779c; }
    .text-\[\#958fb3\] { color: #958fb3; }
    .text-\[\#9b94ba\] { color: #9b94ba; }
    .text-\[\#c7c2de\] { color: #c7c2de; }
    .text-\[\#d1cce6\] { color: #d1cce6; }
    .text-\[\#e4e2f0\] { color: #e4e2f0; }
    .text-\[\#eb4d4b\] { color: #eb4d4b; }
    .text-\[\#f1f2f6\] { color: #f1f2f6; }
    .text-\[\#f6b93b\] { color: #f6b93b; }
    .text-\[9px\] { font-size: 10px; }
    .text-\[10px\] { font-size: 11px; }
    .text-\[11px\] { font-size: 12px; }
    .text-\[12px\] { font-size: 13px; }
    .text-\[13px\] { font-size: 14px; }
    .text-\[14px\] { font-size: 15px; }
    .text-xs { font-size: 0.8rem; }
    .text-sm { font-size: 0.95rem; }
    .text-base { font-size: 1.05rem; }
    @media (min-width: 640px) {
      .sm\:text-lg { font-size: 1.15rem; }
      .sm\:text-\[16px\] { font-size: 17px; }
    }

    .pixel-window {
      background: #1a1726;
      border: 3px solid #59517a;
      box-shadow:
        inset 3px 3px 0px #2b2640,
        inset -3px -3px 0px #110f1a;
    }

    .pixel-inset {
      background: #12101c;
      border: 2px solid #383252;
      box-shadow:
        inset 2px 2px 0px #09080f,
        inset -2px -2px 0px #242036;
    }

    .pixel-btn {
      border: 2px solid #09080f;
      box-shadow:
        inset 2px 2px 0px rgba(255, 255, 255, 0.22),
        inset -2px -2px 0px rgba(0, 0, 0, 0.45),
        2px 2px 0px #09080f;
      transition: transform 0.06s steps(2);
      cursor: pointer;
    }

    .pixel-btn:active:not(:disabled) {
      transform: translate(2px, 2px);
      box-shadow:
        inset 2px 2px 0px rgba(0, 0, 0, 0.4),
        0px 0px 0px #09080f;
    }

    .pixel-btn:disabled {
      opacity: 0.4;
      cursor: not-allowed;
    }

    .card-stage {
      transition: transform 0.18s steps(4), opacity 0.18s steps(4);
    }
    .fly-left {
      transform: translateX(-110px) rotate(-8deg) !important;
      opacity: 0;
    }
    .fly-right {
      transform: translateX(110px) rotate(8deg) !important;
      opacity: 0;
    }
    .fly-down {
      transform: translateY(55px) !important;
      opacity: 0;
    }

    .glow-trash {
      border-color: #eb4d4b !important;
      box-shadow: inset 0 0 18px rgba(235, 77, 75, 0.35) !important;
    }
    .glow-keep {
      border-color: #78e08f !important;
      box-shadow: inset 0 0 18px rgba(120, 224, 143, 0.35) !important;
    }
    .glow-move {
      border-color: #686de0 !important;
      box-shadow: inset 0 0 18px rgba(104, 109, 224, 0.35) !important;
    }

    @keyframes statBump {
      0% { transform: scale(1); }
      40% { transform: scale(1.22); color: #ffffff; }
      100% { transform: scale(1); }
    }
    .stat-bump {
      display: inline-block;
      animation: statBump 0.28s steps(3);
    }

    .crt-scanlines {
      background: repeating-linear-gradient(
        0deg,
        rgba(0, 0, 0, 0.18),
        rgba(0, 0, 0, 0.18) 2px,
        transparent 2px,
        transparent 4px
      );
    }

    @keyframes pixelFloat {
      0%, 100% { transform: translateY(0px); }
      50% { transform: translateY(-4px); }
    }
    .float-anim {
      animation: pixelFloat 1.6s steps(2) infinite;
    }

    .arcade-quip {
      text-shadow:
        -2px -2px 0 #09080f,
         2px -2px 0 #09080f,
        -2px  2px 0 #09080f,
         2px  2px 0 #09080f,
         0px  4px 0 #09080f;
      animation: arcadeQuipPop 1.05s steps(6) forwards;
    }

    @keyframes arcadeQuipPop {
      0% { opacity: 0; transform: translate(-50%, 10px) rotate(-10deg) scale(0.45); }
      18% { opacity: 1; transform: translate(-50%, -8px) rotate(-5deg) scale(1.22); }
      34% { transform: translate(-48%, -12px) rotate(-8deg) scale(0.94); }
      50% { transform: translate(-52%, -15px) rotate(-4deg) scale(1.12); }
      70% { opacity: 1; transform: translate(-50%, -22px) rotate(-6deg) scale(1.0); }
      100% { opacity: 0; transform: translate(-50%, -44px) rotate(-9deg) scale(0.75); }
    }
  </style>
</head>
<body class="h-screen w-screen flex items-center justify-center p-2">

  <div class="pixel-window w-full h-full flex flex-col relative">
    <div id="quipContainer" class="pointer-events-none absolute inset-0 z-50 overflow-hidden"></div>

    <!-- Шапка окна -->
    <div class="bg-[#28223b] border-b-2 border-[#59517a] px-3 py-2 flex items-center justify-between gap-2 shrink-0">
      <div class="flex items-center gap-2">
        <span class="inline-block w-2.5 h-2.5 bg-[#78e08f] border border-[#09080f]"></span>
        <span class="pixel-font text-[12px] text-[#f1f2f6] tracking-wider">FILESWIPE.EXE</span>
      </div>

      <div class="flex items-center gap-1.5">
        <button
          onclick="rescanCurrentDrive(true)"
          class="pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2 py-1 pixel-font text-[10px] text-[#f6b93b]"
          title="Rescan Drive & Reset Kept [F5]"
        >
          SCAN
        </button>

        <button
          onclick="openHelpModal()"
          class="pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2 py-1 pixel-font text-[10px] text-[#d1cce6]"
          title="Горячие клавиши / Hotkeys [?]"
        >
          ?
        </button>

        <button
          id="sfxToggleBtn"
          onclick="toggleSfx()"
          class="pixel-btn bg-[#3c355c] hover:bg-[#4b4372] p-1.5 text-[#78e08f] flex items-center justify-center"
          title="Sound On / Off"
        >
          <svg id="iconSoundOn" class="w-4 h-4" viewBox="0 0 16 16" fill="currentColor">
            <rect x="2" y="6" width="3" height="4"/>
            <rect x="5" y="5" width="2" height="6"/>
            <rect x="7" y="3" width="2" height="10"/>
            <rect x="11" y="6" width="1" height="4"/>
            <rect x="13" y="4" width="1" height="8"/>
          </svg>
          <svg id="iconSoundOff" class="w-4 h-4 hidden" viewBox="0 0 16 16" fill="currentColor">
            <rect x="2" y="6" width="3" height="4"/>
            <rect x="5" y="5" width="2" height="6"/>
            <rect x="7" y="3" width="2" height="10"/>
            <rect x="11" y="5" width="1" height="1"/>
            <rect x="14" y="5" width="1" height="1"/>
            <rect x="12" y="6" width="2" height="1"/>
            <rect x="12" y="7" width="2" height="2"/>
            <rect x="12" y="9" width="2" height="1"/>
            <rect x="11" y="10" width="1" height="1"/>
            <rect x="14" y="10" width="1" height="1"/>
          </svg>
        </button>

        <button
          id="langToggleBtn"
          onclick="toggleLanguage()"
          class="pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2.5 py-1 pixel-font text-[10px] text-white"
        >
          RU
        </button>
      </div>
    </div>

    <div class="p-3 flex-1 flex flex-col gap-2.5 min-h-0">

      <!-- Панель ранга и комбо -->
      <div class="pixel-inset px-2.5 py-1.5 flex items-center justify-between gap-2 shrink-0">
        <span class="pixel-font text-[10px] text-[#f6b93b]" id="rankBadge">LVL 1 // НОВИЧОК</span>
        <div class="flex items-center gap-2">
          <span id="comboBadge" class="pixel-font text-[10px] text-[#78e08f] opacity-0 transition-opacity">COMBO x1</span>
          <div class="w-20 h-2.5 bg-[#0e0c16] border border-[#4a436b] p-0.5">
            <div id="xpBar" class="h-full bg-[#78e08f] transition-all duration-150" style="width: 10%;"></div>
          </div>
        </div>
      </div>

      <!-- Реальные диски ПК -->
      <div class="pixel-inset p-2 flex flex-col gap-1.5 shrink-0">
        <div class="flex items-center justify-between gap-2">
          <span id="diskSelectLabel" class="pixel-font text-[9px] text-[#958fb3] truncate">ДИСКИ ПК:</span>
          <div class="flex items-center gap-2 shrink-0">
            <button
              id="pickScanFolderBtn"
              onclick="pickCustomScanFolder()"
              class="pixel-btn bg-[#2b2640] hover:bg-[#3c355c] px-1.5 py-0.5 pixel-font text-[9px] text-[#f6b93b]"
              title="Выбрать конкретную папку для разбора"
            >
              + ПАПКА
            </button>
            <span id="diskFreeSpace" class="sys-mono text-[11px] text-[#78e08f]">FREE: -- GB</span>
          </div>
        </div>
        <div class="grid grid-cols-3 gap-1.5" id="diskSelectorGroup"></div>
      </div>

      <!-- Фильтры и сортировка -->
      <div class="flex items-center justify-between gap-1.5 shrink-0">
        <div class="flex gap-1" id="filterGroup">
          <button onclick="setFilter('24h', this)" class="filter-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">24Ч</button>
          <button onclick="setFilter('7d', this)" class="filter-btn pixel-btn bg-[#f6b93b] px-2 py-1 pixel-font text-[10px] text-[#14121d]">7Д</button>
          <button onclick="setFilter('14d', this)" class="filter-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">14Д</button>
          <button onclick="setFilter('30d', this)" class="filter-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">30Д</button>
          <button id="dateSortBtn" onclick="toggleDateSort()" class="pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2 py-1 pixel-font text-[10px] text-[#78e08f]" title="Сортировка по дате: NEW / OLD">NEW</button>
          <button id="sizeSortBtn" onclick="toggleSizeSort()" class="pixel-btn bg-[#27233a] hover:bg-[#383252] px-2 py-1 pixel-font text-[10px] text-[#958fb3]" title="Сортировка по размеру: BIG / SMALL">BIG</button>
        </div>

        <div class="flex gap-1" id="typeGroup">
          <button onclick="setTypeFilter('all', this)" data-type="all" class="type-btn pixel-btn bg-[#686de0] px-2 py-1 pixel-font text-[10px] text-white">ВСЕ</button>
          <button onclick="setTypeFilter('img', this)" data-type="img" class="type-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">ФОТО</button>
          <button onclick="setTypeFilter('vid', this)" data-type="vid" class="type-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">ВИДЕО</button>
          <button onclick="setTypeFilter('aud', this)" data-type="aud" class="type-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">АУДИО</button>
          <button onclick="setTypeFilter('bin', this)" data-type="bin" class="type-btn pixel-btn bg-[#27233a] px-2 py-1 pixel-font text-[10px] text-[#958fb3]">АРХИВ</button>
        </div>
      </div>

      <!-- Счётчик очереди и шкала прогресса -->
      <div class="flex flex-col gap-1 px-0.5 shrink-0">
        <div class="flex items-center justify-between pixel-font text-[11px] text-[#958fb3]">
          <span id="queueCounter">ОЧЕРЕДЬ: 0 / 0</span>
          <div>
            <span id="freedLabel">ОЧИЩЕНО:</span>
            <span id="freedValue" class="text-[#78e08f]">0.0 MB</span>
          </div>
        </div>
        <div class="w-full h-1.5 bg-[#0e0c16] border border-[#383252]">
          <div id="queueBar" class="h-full bg-[#f6b93b] transition-all duration-150" style="width: 0%;"></div>
        </div>
      </div>

      <!-- Центральная карточка -->
      <div id="fileCard" class="card-stage pixel-inset p-3 flex-1 flex flex-col justify-between gap-2 relative min-h-0">
        <div id="previewScreen" class="relative w-full flex-1 bg-[#0e0c16] border-2 border-[#2d2745] flex flex-col items-center justify-center overflow-hidden p-2 min-h-[140px]">
          <div class="crt-scanlines absolute inset-0 pointer-events-none z-10"></div>

          <button
            id="quickOpenBtn"
            onclick="quickPreviewFile()"
            class="pixel-btn absolute top-2 left-2 z-20 bg-[#27233a] hover:bg-[#383252] px-2 py-1 pixel-font text-[9px] text-[#d1cce6]"
            title="Open / Reveal File [Space]"
          >
            [SPACE]
          </button>

          <div id="previewContent" class="relative z-0 flex flex-col items-center justify-center text-center w-full h-full overflow-hidden"></div>
        </div>

        <div class="flex flex-col gap-1.5 px-1 shrink-0">
          <div class="flex items-center justify-between gap-2">
            <span id="fileBadge" class="pixel-font text-[12px] px-2 py-0.5 bg-[#2b2640] text-[#f6b93b] border border-[#4f4673]">---</span>
            <span id="fileAge" class="pixel-font text-[13px] text-[#c7c2de]">---</span>
          </div>

          <div id="fileName" class="sys-mono text-base sm:text-lg font-bold text-white truncate">---</div>
          <div id="fileLocation" class="sys-mono text-xs text-[#9b94ba] truncate">---</div>

          <div class="flex items-center justify-between pt-0.5">
            <span id="fileSize" class="pixel-font text-[14px] text-[#78e08f] font-bold">0.0 MB</span>
            <span id="swipeHint" class="pixel-font text-[11px] text-[#7e779c]">[СТРЕЛКИ / КНОПКИ]</span>
          </div>
        </div>
      </div>

      <!-- Строка статуса -->
      <div class="pixel-inset px-2.5 py-1.5 flex items-center justify-between gap-2 shrink-0">
        <span id="statusLog" class="truncate sys-mono text-xs text-[#958fb3]">СКАНИРОВАНИЕ ДИСКА...</span>
        <button
          id="undoBtn"
          onclick="undoAction()"
          disabled
          class="pixel-btn shrink-0 bg-[#2b2640] px-2 py-0.5 pixel-font text-[9px] text-[#f6b93b]"
        >
          &lt; НАЗАД
        </button>
      </div>

      <!-- Кнопки управления -->
      <div class="grid grid-cols-3 gap-2 shrink-0">
        <button
          id="trashBtn"
          onclick="handleAction('trash')"
          class="pixel-btn bg-[#eb4d4b] hover:bg-[#ff5e5b] py-3 px-2 flex flex-col items-center justify-center gap-1 text-[#14121d]"
        >
          <span class="pixel-font text-[11px] font-bold" id="btnTrashText">В КОРЗИНУ</span>
          <span class="pixel-font text-[10px] leading-none opacity-80">[ &lt;- ]</span>
        </button>

        <button
          id="moveBtn"
          onclick="openMoveModal()"
          class="pixel-btn bg-[#686de0] hover:bg-[#7d82f2] py-3 px-2 flex flex-col items-center justify-center gap-1 text-white"
        >
          <span class="pixel-font text-[11px] font-bold" id="btnMoveText">В ПАПКУ</span>
          <span class="pixel-font text-[10px] leading-none opacity-80">[ v ]</span>
        </button>

        <button
          id="keepBtn"
          onclick="handleAction('keep')"
          class="pixel-btn bg-[#78e08f] hover:bg-[#8ef0a4] py-3 px-2 flex flex-col items-center justify-center gap-1 text-[#14121d]"
        >
          <span class="pixel-font text-[11px] font-bold" id="btnKeepText">ОСТАВИТЬ</span>
          <span class="pixel-font text-[10px] leading-none opacity-80">[ -&gt; ]</span>
        </button>
      </div>
    </div>
  </div>

  <!-- Модалка выбора папки назначения -->
  <div id="moveModal" class="hidden fixed inset-0 bg-black/75 flex items-center justify-center p-4 z-50">
    <div class="pixel-window w-full max-w-xs p-3 flex flex-col gap-3">
      <div class="flex items-center justify-between border-b-2 border-[#383252] pb-2">
        <span id="modalTitle" class="pixel-font text-[11px] text-[#f6b93b]">ПЕРЕНЕСТИ НА ДИСК / В ПАПКУ:</span>
        <button onclick="closeMoveModal()" class="pixel-font text-[11px] text-[#eb4d4b]">X</button>
      </div>
      <div id="quickPresetsList" class="flex flex-col gap-2 sys-mono text-xs"></div>
      <button id="browseCustomBtn" onclick="pickNativeFolder()" class="pixel-btn bg-[#352f4d] hover:bg-[#453d63] p-2 text-left sys-mono text-xs text-[#f6b93b] font-bold">
        + Выбрать любую папку на ПК...
      </button>
      <button id="modalCancelBtn" onclick="closeMoveModal()" class="pixel-btn bg-[#3c355c] py-1.5 pixel-font text-[10px] text-white">
        ОТМЕНА
      </button>
    </div>
  </div>

  <!-- Модалка горячих клавиш -->
  <div id="helpModal" class="hidden fixed inset-0 bg-black/75 flex items-center justify-center p-4 z-50" onclick="if(event.target===this) closeHelpModal()">
    <div class="pixel-window w-full max-w-xs p-3 flex flex-col gap-2.5">
      <div class="flex items-center justify-between border-b-2 border-[#383252] pb-2">
        <span id="helpModalTitle" class="pixel-font text-[11px] text-[#f6b93b]">УПРАВЛЕНИЕ И КЛАВИШИ:</span>
        <button onclick="closeHelpModal()" class="pixel-font text-[11px] text-[#eb4d4b]">X</button>
      </div>
      <div id="helpRowsList" class="flex flex-col gap-1.5 sys-mono text-xs text-[#e4e2f0]"></div>
      <button id="helpCloseBtn" onclick="closeHelpModal()" class="pixel-btn bg-[#3c355c] py-1.5 pixel-font text-[10px] text-white">
        ПОНЯТНО
      </button>
    </div>
  </div>

  <script>
    const I18N = {
      ru: {
        diskSelect: "ДИСКИ ПК (СЧИТАНО АВТОМАТИЧЕСКИ):",
        pickFolder: "+ ПАПКА",
        filters: { "24h": "24Ч", "7d": "7Д", "14d": "14Д", "30d": "30Д" },
        sorts: { new: "НОВ", old: "СТАР", big: "БОЛЬШ", small: "МАЛ" },
        types: { all: "ВСЕ", img: "ФОТО", vid: "ВИДЕО", aud: "АУДИО", bin: "АРХИВ" },
        freed: "ОЧИЩЕНО:",
        queue: (left, total) => `ОЧЕРЕДЬ: ${left} / ${total}`,
        hint: "[СТРЕЛКИ / КНОПКИ]",
        scanning: "СКАНИРОВАНИЕ ДИСКА...",
        undo: "< НАЗАД",
        trash: "В КОРЗИНУ",
        move: "В ПАПКУ",
        keep: "ОСТАВИТЬ",
        modalTitle: "ПЕРЕНЕСТИ НА ДИСК / В ПАПКУ:",
        browseCustom: "+ Выбрать любую папку на ПК...",
        modalCancel: "ОТМЕНА",
        helpTitle: "УПРАВЛЕНИЕ И КЛАВИШИ:",
        helpClose: "ПОНЯТНО",
        helpRows: [
          ["[ ← ]", "Отправить файл в корзину"],
          ["[ ↓ ]", "Перенести файл в папку"],
          ["[ → ]", "Оставить файл на месте"],
          ["[ SPACE ]", "Открыть / показать в папке"],
          ["[ CTRL+Z ]", "Отменить прошлое действие"],
          ["[ F5 ]", "Пересканировать заново"]
        ],
        emptyTitle: "ДИСК ЧИСТ!",
        emptySub: "ВСЕ СВЕЖИЕ ФАЙЛЫ РАЗОБРАНЫ",
        ranks: ["LVL 1 // НОВИЧОК", "LVL 2 // ЧИСТИЛЬЩИК", "LVL 3 // АРХИМАГ", "LVL 4 // ПОВЕЛИТЕЛЬ ДИСКОВ"],
        sortedSuffix: (n) => `• ${n} ФАЙЛ.`,
        logTrash: (name) => `В КОРЗИНЕ: ${name}`,
        logKeep: (name) => `ОСТАВЛЕНО: ${name}`,
        logMove: (dir) => `ПЕРЕНЕСЕНО В ${dir}`,
        logUndo: (name) => `ВОЗВРАТ: ${name}`,
        logDisk: (root, label) => `ИСТОЧНИК: ${root} [${label}]`,
        logOpen: (name) => `ОТКРЫТИЕ: ${name}`,
        logReveal: (name) => `ПОКАЗАНО В ПАПКЕ: ${name}`,
        quips: {
          trash: ["ТУДА ЭТОТ ФАЙЛ!", "МИНУС ХЛАМ!", "В ТОПКУ ЕГО!", "БАЙ-БАЙ, МУСОР!", "ДИСК СКАЗАЛ СПАСИБО!"],
          keep: ["ГОДНОТА, ОСТАВЛЯЕМ!", "ПУСТЬ ЖИВЁТ!", "ПО КРАСОТЕ!", "ЭТО НАМ НАДО!"],
          move: ["УЛЕТЕЛ В ПАПКУ!", "ЧЁТКО ПО ПОЛКАМ!", "ПОРЯДОК НАВЕДЁН!"]
        }
      },
      en: {
        diskSelect: "DETECTED PC DRIVES:",
        pickFolder: "+ FOLDER",
        filters: { "24h": "24H", "7d": "7D", "14d": "14D", "30d": "30D" },
        sorts: { new: "NEW", old: "OLD", big: "BIG", small: "SMALL" },
        types: { all: "ALL", img: "IMG", vid: "VID", aud: "AUD", bin: "EXE/ZIP" },
        freed: "FREED:",
        queue: (left, total) => `QUEUE: ${left} / ${total}`,
        hint: "[ARROWS / BUTTONS]",
        scanning: "SCANNING DRIVE...",
        undo: "< UNDO",
        trash: "TRASH",
        move: "MOVE",
        keep: "KEEP",
        modalTitle: "MOVE TO DRIVE / FOLDER:",
        browseCustom: "+ Browse any folder on PC...",
        modalCancel: "CANCEL",
        helpTitle: "CONTROLS & HOTKEYS:",
        helpClose: "GOT IT",
        helpRows: [
          ["[ ← ]", "Move file to Trash"],
          ["[ ↓ ]", "Move file to Folder"],
          ["[ → ]", "Keep file"],
          ["[ SPACE ]", "Open / reveal in Explorer"],
          ["[ CTRL+Z ]", "Undo last action"],
          ["[ F5 ]", "Rescan current source"]
        ],
        emptyTitle: "DRIVE CLEAR!",
        emptySub: "ALL RECENT FILES REVIEWED",
        ranks: ["LVL 1 // ROOKIE", "LVL 2 // SWEEPER", "LVL 3 // ARCHMAGE", "LVL 4 // DISK OVERLORD"],
        sortedSuffix: (n) => `• ${n} SORTED`,
        logTrash: (name) => `TRASHED: ${name}`,
        logKeep: (name) => `KEPT: ${name}`,
        logMove: (dir) => `MOVED TO ${dir}`,
        logUndo: (name) => `REVERTED: ${name}`,
        logDisk: (root, label) => `SOURCE: ${root} [${label}]`,
        logOpen: (name) => `OPENING: ${name}`,
        logReveal: (name) => `SHOWN IN FOLDER: ${name}`,
        quips: {
          trash: ["YEET TO TRASH!", "BYE-BYE JUNK!", "CLEANED UP!", "DISK SAYS THANKS!", "OUTTA HERE!"],
          keep: ["GOOD STUFF, KEPT!", "SAFE & SOUND!", "WORTH KEEPING!"],
          move: ["MOVED ACROSS DRIVES!", "NEATLY FILED!", "RIGHT ON TARGET!"]
        }
      }
    };

    let lang = "ru";
    let sfxEnabled = true;
    let drives = [];
    let currentDrive = null;
    let currentFilter = "7d";
    let currentTypeFilter = "all";
    let currentSort = "new";
    let dateSortDir = "new";
    let sizeSortDir = "big";
    let deck = [];
    let currentIndex = 0;
    let historyStack = [];
    let freedMB = 0;
    let xpPoints = 0;
    let sortedCount = 0;
    let comboCount = 0;
    let animating = false;
    let renderToken = 0;
    let keptPaths = new Set();
    let customDirs = [];

    function playBlip(freq = 440, duration = 0.06, type = "square") {
      if (!sfxEnabled) return;
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = type;
        osc.frequency.setValueAtTime(freq, ctx.currentTime);
        gain.gain.setValueAtTime(0.04, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + duration);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + duration);
      } catch (e) {}
    }

    function toggleSfx() {
      sfxEnabled = !sfxEnabled;
      const btn = document.getElementById("sfxToggleBtn");
      document.getElementById("iconSoundOn").classList.toggle("hidden", !sfxEnabled);
      document.getElementById("iconSoundOff").classList.toggle("hidden", sfxEnabled);
      btn.classList.toggle("text-[#78e08f]", sfxEnabled);
      btn.classList.toggle("text-[#eb4d4b]", !sfxEnabled);
      if (sfxEnabled) playBlip(720, 0.05);
      persistState();
    }

    function getPixelIcon(kind, ext) {
      if (kind === "exe") {
        return `
          <svg class="w-14 h-14 float-anim mb-1.5" viewBox="0 0 16 16" fill="none">
            <rect x="2" y="2" width="12" height="12" fill="#f6b93b"/>
            <rect x="3" y="3" width="10" height="2" fill="#1a1726"/>
            <rect x="4" y="7" width="3" height="3" fill="#1a1726"/>
            <rect x="9" y="7" width="3" height="3" fill="#1a1726"/>
            <rect x="6" y="11" width="4" height="2" fill="#1a1726"/>
          </svg>
          <span class="pixel-font text-[9px] text-[#7e779c] tracking-widest">${ext} EXECUTABLE</span>`;
      }
      if (kind === "zip") {
        return `
          <svg class="w-14 h-14 float-anim mb-1.5" viewBox="0 0 16 16" fill="none">
            <rect x="3" y="1" width="10" height="14" fill="#a55eea"/>
            <rect x="7" y="2" width="2" height="2" fill="#1a1726"/>
            <rect x="7" y="5" width="2" height="2" fill="#1a1726"/>
            <rect x="7" y="8" width="2" height="2" fill="#1a1726"/>
            <rect x="6" y="11" width="4" height="3" fill="#f6b93b"/>
          </svg>
          <span class="pixel-font text-[9px] text-[#7e779c] tracking-widest">${ext} ARCHIVE</span>`;
      }
      if (kind === "aud") {
        return `
          <svg class="w-14 h-14 float-anim mb-2" viewBox="0 0 16 16" fill="none">
            <rect x="5" y="2" width="7" height="2" fill="#78e08f"/>
            <rect x="5" y="4" width="2" height="7" fill="#78e08f"/>
            <rect x="10" y="4" width="2" height="6" fill="#78e08f"/>
            <rect x="2" y="10" width="5" height="4" fill="#f6b93b"/>
            <rect x="8" y="9" width="4" height="4" fill="#f6b93b"/>
          </svg>`;
      }
      return `
        <svg class="w-14 h-14 float-anim mb-1.5" viewBox="0 0 16 16" fill="none">
          <rect x="3" y="1" width="10" height="14" fill="#e4e2f0"/>
          <rect x="5" y="4" width="6" height="1" fill="#1a1726"/>
          <rect x="5" y="7" width="6" height="1" fill="#1a1726"/>
          <rect x="5" y="10" width="4" height="1" fill="#eb4d4b"/>
        </svg>
        <span class="pixel-font text-[9px] text-[#7e779c] tracking-widest">${ext} FILE</span>`;
    }

    function formatAge(sec) {
      if (sec < 60) return lang === "ru" ? "ТОЛЬКО ЧТО" : "JUST NOW";
      if (sec < 3600) {
        const m = Math.floor(sec / 60);
        return lang === "ru" ? `${m} МИН НАЗАД` : `${m}M AGO`;
      }
      if (sec < 86400) {
        const h = Math.floor(sec / 3600);
        return lang === "ru" ? `${h} Ч НАЗАД` : `${h}H AGO`;
      }
      const d = Math.floor(sec / 86400);
      return lang === "ru" ? `${d} ДН НАЗАД` : `${d}D AGO`;
    }

    function formatMB(mb) {
      if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`;
      return `${mb.toFixed(1)} MB`;
    }

    function toggleLanguage() {
      lang = lang === "ru" ? "en" : "ru";
      playBlip(580, 0.05);
      applyTranslations();
      renderCard();
      persistState();
    }

    function applyTranslations() {
      const t = I18N[lang];
      document.getElementById("langToggleBtn").textContent = lang.toUpperCase();
      document.getElementById("diskSelectLabel").textContent = t.diskSelect;
      document.getElementById("pickScanFolderBtn").textContent = t.pickFolder;
      document.getElementById("freedLabel").textContent = t.freed;
      document.getElementById("undoBtn").textContent = t.undo;
      document.getElementById("btnTrashText").textContent = t.trash;
      document.getElementById("btnMoveText").textContent = t.move;
      document.getElementById("btnKeepText").textContent = t.keep;
      document.getElementById("modalTitle").textContent = t.modalTitle;
      document.getElementById("browseCustomBtn").textContent = t.browseCustom;
      document.getElementById("modalCancelBtn").textContent = t.modalCancel;
      document.getElementById("helpModalTitle").textContent = t.helpTitle;
      document.getElementById("helpCloseBtn").textContent = t.helpClose;

      const helpList = document.getElementById("helpRowsList");
      if (helpList) {
        helpList.innerHTML = t.helpRows
          .map(
            ([key, desc]) =>
              `<div class="flex items-center justify-between bg-[#12101c] border border-[#383252] px-2 py-1.5">
                <span class="pixel-font text-[10px] text-[#78e08f]">${key}</span>
                <span class="text-[11px] text-[#c7c2de]">${desc}</span>
              </div>`
          )
          .join("");
      }

      const filterBtns = document.querySelectorAll(".filter-btn");
      const keys = ["24h", "7d", "14d", "30d"];
      filterBtns.forEach((btn, idx) => {
        if (keys[idx]) btn.textContent = t.filters[keys[idx]];
      });

      document.querySelectorAll(".type-btn").forEach(btn => {
        const typeKey = btn.dataset.type;
        if (typeKey && t.types[typeKey]) {
          btn.textContent = t.types[typeKey];
        }
      });

      updateSortButtonsUI();
      updateRankUI(false);
    }

    function updateRankUI(leveledUp = false) {
      const t = I18N[lang];
      const rankIdx = Math.min(t.ranks.length - 1, Math.floor(xpPoints / 75));
      const badgeEl = document.getElementById("rankBadge");
      badgeEl.textContent = `${t.ranks[rankIdx]} ${t.sortedSuffix(sortedCount)}`;
      if (leveledUp) {
        badgeEl.classList.remove("text-[#f6b93b]");
        badgeEl.classList.add("text-[#78e08f]", "stat-bump");
        playBlip(523, 0.06);
        setTimeout(() => playBlip(659, 0.06), 65);
        setTimeout(() => playBlip(784, 0.11), 130);
        setTimeout(() => {
          badgeEl.classList.remove("text-[#78e08f]", "stat-bump");
          badgeEl.classList.add("text-[#f6b93b]");
        }, 900);
      }
      const progress = Math.min(100, ((xpPoints % 75) / 75) * 100 || (xpPoints > 0 ? 100 : 10));
      document.getElementById("xpBar").style.width = `${progress}%`;

      const comboEl = document.getElementById("comboBadge");
      if (comboCount >= 2) {
        comboEl.textContent = `COMBO x${comboCount}`;
        comboEl.classList.remove("opacity-0");
      } else {
        comboEl.classList.add("opacity-0");
      }
    }

    async function persistState() {
      try {
        await window.pywebview.api.save_state({
          keptPaths: Array.from(keptPaths),
          customDirs,
          xpPoints,
          freedMB,
          sortedCount,
          lang,
          sfxEnabled
        });
      } catch (e) {}
    }

    async function initApp() {
      const saved = await window.pywebview.api.load_state();
      if (saved) {
        keptPaths = new Set(saved.keptPaths || []);
        customDirs = saved.customDirs || [];
        xpPoints = saved.xpPoints || 0;
        freedMB = saved.freedMB || 0;
        sortedCount = saved.sortedCount || 0;
        if (saved.lang) lang = saved.lang;
        if (typeof saved.sfxEnabled === "boolean" && !saved.sfxEnabled) {
          sfxEnabled = false;
          document.getElementById("iconSoundOn").classList.add("hidden");
          document.getElementById("iconSoundOff").classList.remove("hidden");
          const btn = document.getElementById("sfxToggleBtn");
          btn.classList.remove("text-[#78e08f]");
          btn.classList.add("text-[#eb4d4b]");
        }
      }

      applyTranslations();
      drives = await window.pywebview.api.get_drives();
      renderDriveButtons();
      if (drives.length > 0) {
        await selectDrive(drives[0]);
      }
    }

    function renderDriveButtons() {
      const group = document.getElementById("diskSelectorGroup");
      group.innerHTML = "";
      drives.forEach((drv) => {
        const isSelected = currentDrive && currentDrive.root === drv.root;
        const btn = document.createElement("button");
        btn.className = `disk-btn pixel-btn px-2 py-1.5 text-left flex flex-col ${
          isSelected ? "bg-[#f6b93b] text-[#14121d]" : "bg-[#27233a] text-[#e4e2f0]"
        }`;
        btn.innerHTML = `
          <span class="pixel-font text-[10px] font-bold ${isSelected ? "" : "text-[#f6b93b]"}">${drv.root}</span>
          <span class="sys-mono text-[10px] truncate ${isSelected ? "opacity-85" : "text-[#958fb3]"}">${drv.label}</span>
        `;
        btn.onclick = () => selectDrive(drv);
        group.appendChild(btn);
      });
    }

    async function selectDrive(drv) {
      currentDrive = drv;
      playBlip(540, 0.05);
      renderDriveButtons();
      document.getElementById("diskFreeSpace").textContent =
        drv.free === "FOLDER" ? drv.label : `FREE: ${drv.free}`;
      setStatus(I18N[lang].logDisk(drv.root, drv.label), "#f6b93b");
      await rescanCurrentDrive(false);
    }

    async function pickCustomScanFolder() {
      playBlip(560, 0.05);
      const startRoot = currentDrive ? currentDrive.root : null;
      const res = await window.pywebview.api.select_scan_folder(startRoot);
      if (!res || res.cancelled || !res.ok) return;
      await selectDrive(res);
    }

    async function rescanCurrentDrive(resetKept = false) {
      if (!currentDrive) return;
      if (resetKept) {
        keptPaths.clear();
        await persistState();
      }
      setStatus(I18N[lang].scanning, "#958fb3");
      const rawFiles = await window.pywebview.api.scan_drive(
        currentDrive.root,
        currentFilter,
        currentTypeFilter,
        currentSort,
        120,
        resetKept
      );
      deck = rawFiles.filter(f => !keptPaths.has(f.fullPath));
      currentIndex = 0;
      await renderCard();
      setStatus(I18N[lang].logDisk(currentDrive.root, currentDrive.label), "#78e08f");
    }

    function updateSortButtonsUI() {
      const t = I18N[lang];
      const dateBtn = document.getElementById("dateSortBtn");
      const sizeBtn = document.getElementById("sizeSortBtn");
      const isDateActive = currentSort === "new" || currentSort === "old";

      dateBtn.textContent = t.sorts[dateSortDir];
      sizeBtn.textContent = t.sorts[sizeSortDir];

      if (isDateActive) {
        dateBtn.className = "pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2 py-1 pixel-font text-[10px] text-[#78e08f]";
        sizeBtn.className = "pixel-btn bg-[#27233a] hover:bg-[#383252] px-2 py-1 pixel-font text-[10px] text-[#958fb3]";
      } else {
        sizeBtn.className = "pixel-btn bg-[#3c355c] hover:bg-[#4b4372] px-2 py-1 pixel-font text-[10px] text-[#eb4d4b]";
        dateBtn.className = "pixel-btn bg-[#27233a] hover:bg-[#383252] px-2 py-1 pixel-font text-[10px] text-[#958fb3]";
      }
    }

    async function toggleDateSort() {
      if (currentSort === "new" || currentSort === "old") {
        dateSortDir = dateSortDir === "new" ? "old" : "new";
      }
      currentSort = dateSortDir;
      playBlip(dateSortDir === "new" ? 560 : 440, 0.05);
      updateSortButtonsUI();
      await rescanCurrentDrive(false);
    }

    async function toggleSizeSort() {
      if (currentSort === "big" || currentSort === "small") {
        sizeSortDir = sizeSortDir === "big" ? "small" : "big";
      }
      currentSort = sizeSortDir;
      playBlip(sizeSortDir === "big" ? 680 : 490, 0.05);
      updateSortButtonsUI();
      await rescanCurrentDrive(false);
    }

    async function setFilter(filterKey, btnEl) {
      currentFilter = filterKey;
      playBlip(520, 0.04);
      document.querySelectorAll(".filter-btn").forEach(b => {
        b.classList.remove("bg-[#f6b93b]", "text-[#14121d]");
        b.classList.add("bg-[#27233a]", "text-[#958fb3]");
      });
      btnEl.classList.remove("bg-[#27233a]", "text-[#958fb3]");
      btnEl.classList.add("bg-[#f6b93b]", "text-[#14121d]");
      await rescanCurrentDrive(false);
    }

    async function setTypeFilter(typeKey, btnEl) {
      currentTypeFilter = typeKey;
      playBlip(620, 0.04);
      document.querySelectorAll(".type-btn").forEach(b => {
        b.classList.remove("bg-[#686de0]", "text-white");
        b.classList.add("bg-[#27233a]", "text-[#958fb3]");
      });
      btnEl.classList.remove("bg-[#27233a]", "text-[#958fb3]");
      btnEl.classList.add("bg-[#686de0]", "text-white");
      await rescanCurrentDrive(false);
    }

    async function renderCard() {
      const token = ++renderToken;
      const t = I18N[lang];
      const left = Math.max(0, deck.length - currentIndex);
      document.getElementById("queueCounter").textContent = t.queue(left, deck.length);
      const pct = deck.length > 0 ? Math.min(100, Math.round((currentIndex / deck.length) * 100)) : 100;
      const barEl = document.getElementById("queueBar");
      if (barEl) barEl.style.width = `${pct}%`;

      document.getElementById("freedValue").textContent = formatMB(freedMB);
      document.getElementById("undoBtn").disabled = historyStack.length === 0;

      const cardEl = document.getElementById("fileCard");
      cardEl.classList.remove("fly-left", "fly-right", "fly-down", "glow-trash", "glow-keep", "glow-move");

      const btns = ["trashBtn", "moveBtn", "keepBtn"].map(id => document.getElementById(id));
      const openBtn = document.getElementById("quickOpenBtn");

      if (currentIndex >= deck.length) {
        btns.forEach(b => (b.disabled = true));
        openBtn.classList.add("hidden");
        document.getElementById("previewContent").innerHTML = `
          <div class="pixel-font text-sm text-[#78e08f] mb-2">${t.emptyTitle}</div>
          <div class="pixel-font text-[10px] text-[#958fb3]">${t.emptySub}</div>
        `;
        document.getElementById("fileBadge").textContent = "DONE";
        document.getElementById("fileAge").textContent = "--:--";
        document.getElementById("fileName").textContent = "---";
        document.getElementById("fileLocation").textContent = currentDrive ? currentDrive.root : "---";
        document.getElementById("fileSize").textContent = "0.0 MB";
        document.getElementById("swipeHint").textContent = "";
        return;
      }

      btns.forEach(b => (b.disabled = false));
      openBtn.classList.remove("hidden");
      const item = deck[currentIndex];

      document.getElementById("fileBadge").textContent = item.ext;
      document.getElementById("fileAge").textContent = formatAge(item.ageSec);
      document.getElementById("fileName").textContent = item.name;
      document.getElementById("fileLocation").textContent = item.dirPath;
      document.getElementById("fileSize").textContent = formatMB(item.sizeMB);
      document.getElementById("swipeHint").textContent = t.hint;

      if (item.kind === "img") {
        const dataUrl = await window.pywebview.api.get_image_preview(item.fullPath);
        if (token !== renderToken) return;
        if (dataUrl) {
          document.getElementById("previewContent").innerHTML = `
            <img src="${dataUrl}" class="smooth-media w-full h-full object-contain" />
          `;
        } else {
          document.getElementById("previewContent").innerHTML = getPixelIcon("doc", item.ext);
        }
      } else if (item.kind === "vid") {
        const videoUrl = await window.pywebview.api.get_media_url(item.fullPath);
        if (token !== renderToken) return;
        if (videoUrl) {
          document.getElementById("previewContent").innerHTML = `
            <video
              src="${videoUrl}"
              class="smooth-media w-full h-full object-contain"
              controls
              autoplay
              muted
              loop
              playsinline
            ></video>
          `;
        } else {
          document.getElementById("previewContent").innerHTML = getPixelIcon("doc", item.ext);
        }
      } else if (item.kind === "aud") {
        const audioUrl = await window.pywebview.api.get_media_url(item.fullPath);
        if (token !== renderToken) return;
        if (audioUrl) {
          document.getElementById("previewContent").innerHTML = `
            <div class="flex flex-col items-center justify-center w-full px-3 gap-2">
              ${getPixelIcon("aud", item.ext)}
              <span class="pixel-font text-[10px] text-[#78e08f] tracking-widest">${item.ext} AUDIO TRACK</span>
              <audio
                src="${audioUrl}"
                class="smooth-media w-full"
                controls
                autoplay
              ></audio>
            </div>
          `;
        } else {
          document.getElementById("previewContent").innerHTML = getPixelIcon("doc", item.ext);
        }
      } else {
        document.getElementById("previewContent").innerHTML = getPixelIcon(item.kind, item.ext);
      }
    }

    function setStatus(text, color = "#958fb3") {
      const log = document.getElementById("statusLog");
      log.textContent = text;
      log.style.color = color;
    }

    async function quickPreviewFile() {
      if (currentIndex >= deck.length) return;
      const item = deck[currentIndex];
      playBlip(760, 0.05);
      const res = await window.pywebview.api.open_file_native(item.fullPath);
      if (res && res.revealed) {
        setStatus(I18N[lang].logReveal(item.name), "#78e08f");
      } else {
        setStatus(I18N[lang].logOpen(item.name), "#f6b93b");
      }
    }

    function spawnQuip(type) {
      const container = document.getElementById("quipContainer");
      const list = I18N[lang].quips[type] || [];
      if (!list.length) return;

      const phrase = list[Math.floor(Math.random() * list.length)];
      const colors = { trash: "#ff6b6b", keep: "#78e08f", move: "#a29bfe" };
      const textColor = colors[type] || "#f6b93b";

      const offsetX = 50 + (Math.floor(Math.random() * 17) - 8);
      const offsetY = 44 + (Math.floor(Math.random() * 11) - 5);

      const el = document.createElement("div");
      el.className = "arcade-quip absolute left-1/2 pixel-font text-[14px] sm:text-[16px] font-bold whitespace-nowrap tracking-wide";
      el.style.left = `${offsetX}%`;
      el.style.top = `${offsetY}%`;
      el.style.color = textColor;
      el.textContent = phrase;

      container.appendChild(el);
      setTimeout(() => { if (el.parentNode) el.remove(); }, 1060);
    }

    function releaseActiveMedia() {
      const media = document.querySelector("#previewContent video, #previewContent audio");
      if (media) {
        try {
          media.pause();
          media.removeAttribute("src");
          media.load();
        } catch (e) {}
      }
      document.getElementById("previewContent").innerHTML = "";
    }

    async function handleAction(type, moveMeta = null) {
      if (animating || currentIndex >= deck.length) return;
      animating = true;
      const item = deck[currentIndex];
      const cardEl = document.getElementById("fileCard");
      const t = I18N[lang];
      let trashId = null;

      if (type === "trash" || type === "move") {
        releaseActiveMedia();
      }

      if (type === "trash") {
        const res = await window.pywebview.api.trash_file(item.fullPath);
        if (!res.ok) {
          animating = false;
          setStatus(`ERR: ${res.error}`, "#eb4d4b");
          return;
        }
        trashId = res.trashId;
        cardEl.classList.add("fly-left", "glow-trash");
        freedMB += item.sizeMB;
        const freedEl = document.getElementById("freedValue");
        freedEl.classList.remove("stat-bump");
        void freedEl.offsetWidth;
        freedEl.classList.add("stat-bump");
        playBlip(220, 0.09);
        setStatus(t.logTrash(item.name), "#eb4d4b");
      } else if (type === "keep") {
        keptPaths.add(item.fullPath);
        cardEl.classList.add("fly-right", "glow-keep");
        playBlip(640, 0.07);
        setStatus(t.logKeep(item.name), "#78e08f");
      } else if (type === "move" && moveMeta) {
        cardEl.classList.add("fly-down", "glow-move");
        playBlip(480, 0.08);
        setStatus(t.logMove(moveMeta.destDir), "#686de0");
      }

      const prevRank = Math.floor(xpPoints / 75);
      spawnQuip(type);
      comboCount += 1;
      sortedCount += 1;
      xpPoints += 15;
      const newRank = Math.floor(xpPoints / 75);
      updateRankUI(newRank > prevRank);
      historyStack.push({ type, item, index: currentIndex, moveMeta, trashId });
      persistState();

      setTimeout(async () => {
        currentIndex += 1;
        animating = false;
        await renderCard();
      }, 190);
    }

    async function undoAction() {
      if (animating || historyStack.length === 0) return;
      const last = historyStack.pop();

      if (last.type === "trash") {
        const res = await window.pywebview.api.restore_trashed_file(last.trashId);
        if (!res.ok) {
          setStatus(`ERR: ${res.error}`, "#eb4d4b");
          return;
        }
        freedMB = Math.max(0, freedMB - last.item.sizeMB);
      } else if (last.type === "keep") {
        keptPaths.delete(last.item.fullPath);
      } else if (last.type === "move" && last.moveMeta) {
        await window.pywebview.api.undo_move(last.moveMeta.movedTo, last.item.fullPath);
      }

      comboCount = 0;
      sortedCount = Math.max(0, sortedCount - 1);
      xpPoints = Math.max(0, xpPoints - 15);
      updateRankUI(false);
      currentIndex = last.index;
      playBlip(390, 0.06);
      setStatus(I18N[lang].logUndo(last.item.name), "#f6b93b");
      persistState();
      await renderCard();
    }

    function openHelpModal() {
      playBlip(580, 0.04);
      document.getElementById("helpModal").classList.remove("hidden");
    }

    function closeHelpModal() {
      document.getElementById("helpModal").classList.add("hidden");
    }

    async function openMoveModal() {
      if (currentIndex >= deck.length) return;
      const modalEl = document.getElementById("moveModal");
      if (!modalEl.classList.contains("hidden")) return;
      modalEl.classList.remove("hidden");
      playBlip(540, 0.04);
      const listEl = document.getElementById("quickPresetsList");
      listEl.innerHTML = "";
      const presets = await window.pywebview.api.get_quick_destinations();
      listEl.innerHTML = "";

      customDirs.forEach((dirPath, idx) => {
        const row = document.createElement("div");
        row.className = "flex items-center gap-1";

        const btn = document.createElement("button");
        btn.className = "pixel-btn flex-1 bg-[#2b2640] hover:bg-[#3c355c] p-2 text-left text-[#78e08f] truncate";
        btn.textContent = `★ ${dirPath}`;
        btn.onclick = () => moveToTargetDir(dirPath);

        const delBtn = document.createElement("button");
        delBtn.className = "pixel-btn bg-[#27233a] hover:bg-[#eb4d4b] px-2 py-2 pixel-font text-[10px] text-[#eb4d4b] hover:text-white";
        delBtn.textContent = "×";
        delBtn.title = "Убрать из избранного";
        delBtn.onclick = async () => {
          customDirs.splice(idx, 1);
          await persistState();
          closeMoveModal();
          openMoveModal();
        };

        row.appendChild(btn);
        row.appendChild(delBtn);
        listEl.appendChild(row);
      });

      presets.forEach(p => {
        if (customDirs.includes(p.path)) return;
        const btn = document.createElement("button");
        btn.className = "pixel-btn bg-[#27233a] hover:bg-[#383252] p-2 text-left text-[#e4e2f0] truncate";
        btn.textContent = `> ${p.label}`;
        btn.onclick = () => moveToTargetDir(p.path);
        listEl.appendChild(btn);
      });
    }

    function closeMoveModal() {
      document.getElementById("moveModal").classList.add("hidden");
    }

    async function moveToTargetDir(targetDir) {
      closeMoveModal();
      releaseActiveMedia();
      const item = deck[currentIndex];
      const res = await window.pywebview.api.move_file_to_dir(item.fullPath, targetDir);
      if (res.ok) {
        await handleAction("move", res);
      } else {
        setStatus(`ERR: ${res.error}`, "#eb4d4b");
      }
    }

    async function pickNativeFolder() {
      closeMoveModal();
      releaseActiveMedia();
      const item = deck[currentIndex];
      const res = await window.pywebview.api.pick_folder_and_move(item.fullPath);
      if (res.cancelled) return;
      if (res.ok) {
        if (res.destDir && !customDirs.includes(res.destDir)) {
          customDirs.unshift(res.destDir);
          customDirs = customDirs.slice(0, 8);
          await persistState();
        }
        await handleAction("move", res);
      } else {
        setStatus(`ERR: ${res.error}`, "#eb4d4b");
      }
    }

    window.addEventListener("keydown", e => {
      if (e.key === "Escape") {
        closeMoveModal();
        closeHelpModal();
        return;
      }
      if (!document.getElementById("moveModal").classList.contains("hidden") || !document.getElementById("helpModal").classList.contains("hidden")) {
        return;
      }
      if (e.key === "ArrowLeft") handleAction("trash");
      if (e.key === "ArrowRight") handleAction("keep");
      if (e.key === "ArrowDown") openMoveModal();
      if (e.key === "F5") { e.preventDefault(); rescanCurrentDrive(true); }
      if (e.key === " ") { e.preventDefault(); quickPreviewFile(); }
      if (e.key === "?" || e.key === "/") openHelpModal();
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") undoAction();
    });

    window.addEventListener("pywebviewready", initApp);
  </script>
</body>
</html>
"""


# =====================================================================
# 5. ТОЧКА ВХОДА В ПРИЛОЖЕНИЕ
# =====================================================================

def main():
    icon_path = ensure_app_icon()
    media_port = start_media_server()
    api = FileSwipeAPI(media_port=media_port)
    window = webview.create_window(
        title="FILESWIPE.EXE",
        html=HTML_UI,
        js_api=api,
        width=680,
        height=780,
        min_size=(620, 680),
        background_color="#0e0c16",
    )
    api.set_window(window)
    window.events.closed += api.flush_staged_trash
    webview.start(icon=str(icon_path))


if __name__ == "__main__":
    main()