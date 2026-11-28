# FileSwipe (FILESWIPE.EXE)

> **Arcade retro-styled desktop file cleaner & disk sorter for Windows and Linux.**  
> Review recent downloads, screenshots, recordings, and clutter with simple swipe-style hotkeys — 100% offline, native desktop window, no browser required.

---

## Features / Возможности

- **Instant Disk & Folder Scanner:** Automatically detects all Windows drives (C:\\, D:\\, etc.) and Linux mounts (/home, /mnt, /media), plus lets you pick any specific folder (+ FOLDER).
- **Built-in Media Preview:** Preview images, videos (with playback & scrubbing), and audio tracks right inside the retro CRT card.
- **Safe Quarantine & Instant Undo (Ctrl+Z):** Files swiped to Trash are staged safely on the same drive for instant rollback and moved to the real OS Recycle Bin / Trash upon exit.
- **Cross-Drive Organizer (Down Arrow):** Move files across drives or into favorite folders with one click.
- **Arcade Progression & SFX:** Built-in 8-bit WebAudio synthesizer (muteable), combo counter, LVL 1-4 ranks, and freed space tracker.
- **Bilingual UI (RU / EN):** Full instant switching between Russian and English.

---

## Controls & Hotkeys / Управление

| Key / Клавиша | Action / Действие |
| :--- | :--- |
| **Left Arrow** | Move file to Trash / В корзину |
| **Down Arrow** | Move file to Folder / Перенести в папку |
| **Right Arrow** | Keep file / Оставить |
| **Space** | Open media or reveal file in Explorer / Открыть или показать в папке |
| **Ctrl + Z** | Undo last action / Отменить действие |
| **F5** | Rescan current drive / Пересканировать заново |
| **?** | Show hotkeys cheat-sheet / Подсказка клавиш |

---

## Quick Start / Запуск из исходников


bash
pip install -r requirements.txt
python file_swipe.py
`

*(On Linux, install GTK/WebKit2 dependencies first: sudo apt install python3-gi gir1.2-webkit2-4.1)*

## Build Executable / Сборка в один файл

bash
pyinstaller --noconsole --onefile --name=FileSwipe file_swipe.py
`
