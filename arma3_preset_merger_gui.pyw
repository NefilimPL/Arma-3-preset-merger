# -*- coding: utf-8 -*-
"""
Arma 3 Preset Merger GUI
Łączy wiele presetów HTML z Arma 3 Launchera, usuwa duplikaty i generuje jeden importowalny preset.

Wymagania:
    pip install PySide6

Uruchomienie:
    python arma3_preset_merger_gui.py

Mechanika:
- Pliki .html można przeciągnąć na pole drop.
- Program pokazuje listę plików i listę modów.
- Duplikaty są usuwane po Steam Workshop ID, a dla modów lokalnych po data-meta/nazwie.
- Przycisk "Generuj" tworzy plik tymczasowy w katalogu TEMP.
- Wygenerowany plik można przeciągnąć z GUI np. na Pulpit, do folderu albo do launchera.
"""

from __future__ import annotations

import html
import json
import re
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import Qt, QThread, Signal, QUrl
from PySide6.QtGui import QDrag, QDragEnterEvent, QDropEvent, QMouseEvent, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtCore import QMimeData


WORKSHOP_ID_RE = re.compile(r"(?:id=|/sharedfiles/filedetails/\?id=)(\d+)", re.IGNORECASE)
OG_IMAGE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ModEntry:
    display_name: str
    source: str
    link: str
    local_meta: str = ""
    duplicate_key: str = ""

    @property
    def is_steam(self) -> bool:
        return self.link.startswith("http://") or self.link.startswith("https://")

    @property
    def workshop_id(self) -> str:
        match = WORKSHOP_ID_RE.search(self.link)
        return match.group(1) if match else ""

    @property
    def key(self) -> str:
        if self.duplicate_key:
            return self.duplicate_key

        workshop_id = self.workshop_id
        if workshop_id:
            return f"steam:{workshop_id}"

        if self.local_meta:
            return "local-meta:" + normalize_text(self.local_meta)

        return "name:" + normalize_text(self.display_name)


def normalize_text(value: str) -> str:
    return " ".join(value.casefold().strip().split())


def escape_text(value: str) -> str:
    """
    Escape tekstu w taki sposób, żeby wynik był XML-safe,
    ale możliwie podobny do eksportu Arma 3 Launchera.
    Nie zamienia apostrofu na &#x27;.
    """
    return html.escape(value, quote=False)


class ArmaPresetParser(HTMLParser):
    """
    Parser prostych presetów HTML generowanych przez Arma 3 Launcher.
    Nie używa BeautifulSoup, żeby skrypt miał tylko jedną zależność: PySide6.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.mods: list[ModEntry] = []

        self._in_mod_row = False
        self._current_td_index = -1
        self._td_text_parts: list[str] = []

        self._display_name = ""
        self._source = ""
        self._link = ""
        self._local_meta = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attrs_dict = {k: (v or "") for k, v in attrs}

        if tag.lower() == "tr" and attrs_dict.get("data-type") == "ModContainer":
            self._in_mod_row = True
            self._current_td_index = -1
            self._display_name = ""
            self._source = ""
            self._link = ""
            self._local_meta = ""
            return

        if not self._in_mod_row:
            return

        if tag.lower() == "td":
            self._current_td_index += 1
            self._td_text_parts = []
            return

        if tag.lower() == "a" and attrs_dict.get("data-type") == "Link":
            self._link = attrs_dict.get("href", "").strip()
            return

        if tag.lower() == "span" and attrs_dict.get("data-type") == "Link":
            self._local_meta = attrs_dict.get("data-meta", "").strip()
            return

    def handle_data(self, data: str) -> None:
        if self._in_mod_row and self._current_td_index >= 0:
            self._td_text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()

        if self._in_mod_row and tag == "td":
            text = " ".join("".join(self._td_text_parts).split()).strip()
            if self._current_td_index == 0:
                self._display_name = text
            elif self._current_td_index == 1:
                self._source = text
            elif self._current_td_index == 2 and not self._link:
                self._link = text
            self._td_text_parts = []
            return

        if self._in_mod_row and tag == "tr":
            name = self._display_name.strip()
            if name:
                source = self._source.strip() or ("Steam" if self._link else "Local")
                self.mods.append(
                    ModEntry(
                        display_name=name,
                        source=source,
                        link=self._link.strip(),
                        local_meta=self._local_meta.strip(),
                    )
                )

            self._in_mod_row = False
            self._current_td_index = -1
            self._display_name = ""
            self._source = ""
            self._link = ""
            self._local_meta = ""


def parse_preset_file(path: Path) -> list[ModEntry]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    parser = ArmaPresetParser()
    parser.feed(text)
    parser.close()
    return parser.mods


def merge_mods(files: Iterable[Path]) -> tuple[list[ModEntry], dict[str, int], int]:
    merged: list[ModEntry] = []
    seen: set[str] = set()
    per_file_count: dict[str, int] = {}
    duplicates = 0

    for file_path in files:
        mods = parse_preset_file(file_path)
        per_file_count[str(file_path)] = len(mods)

        for mod in mods:
            key = mod.key
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            merged.append(mod)

    return merged, per_file_count, duplicates


def build_arma_html(mods: list[ModEntry], title: str = "Arma 3 Mods") -> str:
    rows: list[str] = []

    for mod in mods:
        name = escape_text(mod.display_name)
        source_text = escape_text(mod.source or ("Steam" if mod.is_steam else "Local"))

        if mod.is_steam:
            link = html.escape(mod.link, quote=True)
            link_cell = f'<a href="{link}" data-type="Link">{link}</a>'
            source_class = "from-steam"
        else:
            meta = mod.local_meta or f"local:{mod.display_name}|@{mod.display_name}|"
            meta_escaped = html.escape(meta, quote=True)
            link_cell = f'<span class="whups" data-type="Link" data-meta="{meta_escaped}" />'
            source_class = "from-local"

        rows.append(f"""        <tr data-type="ModContainer">
          <td data-type="DisplayName">{name}</td>
          <td>
            <span class="{source_class}">{source_text}</span>
          </td>
          <td>
            {link_cell}
          </td>
        </tr>""")

    rows_text = "\n".join(rows)

    return f"""<?xml version="1.0" encoding="utf-8"?>
<html>
  <!--Created by Arma 3 Launcher: https://arma3.com-->
  <head>
    <meta name="arma:Type" content="list" />
    <meta name="generator" content="Arma 3 Launcher - https://arma3.com" />
    <title>Arma 3</title>
    <link href="https://fonts.googleapis.com/css?family=Roboto" rel="stylesheet" type="text/css" />
    <style>
body {{
    margin: 0;
    padding: 0;
    color: #fff;
    background: #000;
}}

body, th, td {{
    font: 95%/1.3 Roboto, Segoe UI, Tahoma, Arial, Helvetica, sans-serif;
}}

td {{
    padding: 3px 30px 3px 0;
}}

h1 {{
    padding: 20px 20px 0 20px;
    color: white;
    font-weight: 200;
    font-family: segoe ui;
    font-size: 3em;
    margin: 0;
}}

em {{
    font-variant: italic;
    color:silver;
}}

.before-list {{
    padding: 5px 20px 10px 20px;
}}

.mod-list {{
    background: #222222;
    padding: 20px;
}}

.dlc-list {{
    background: #222222;
    padding: 20px;
}}

.footer {{
    padding: 20px;
    color:gray;
}}

.whups {{
    color:gray;
}}

a {{
    color: #D18F21;
    text-decoration: underline;
}}

a:hover {{
    color:#F1AF41;
    text-decoration: none;
}}

.from-steam {{
    color: #449EBD;
}}
.from-local {{
    color: gray;
}}
</style>
  </head>
  <body>
    <h1>Arma 3 Mods</h1>
    <p class="before-list">
      <em>To import this preset, drag this file onto the Launcher window. Or click the MODS tab, then PRESET in the top right, then IMPORT at the bottom, and finally select this file.</em>
    </p>
    <div class="mod-list">
      <table>
{rows_text}
      </table>
    </div>
    <div class="footer">
      <span>Created by Arma 3 Launcher by Bohemia Interactive.</span>
    </div>
  </body>
</html>
"""


class ThumbBatchLoader(QThread):
    """
    Pobiera miniaturki sekwencyjnie, a nie 40+ zapytań naraz.
    To jest stabilniejsze dla Steam i dla słabszych połączeń.
    """
    loaded = Signal(str, bytes)
    failed = Signal(str, str)

    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__()
        self.items = items

    def run(self) -> None:
        for workshop_id, workshop_url in self.items:
            if self.isInterruptionRequested():
                return

            try:
                data = get_workshop_thumbnail_bytes(workshop_id, workshop_url)
                if data:
                    self.loaded.emit(workshop_id, data)
                else:
                    self.failed.emit(workshop_id, "Brak adresu miniaturki")
            except Exception as exc:
                self.failed.emit(workshop_id, str(exc))


def get_workshop_thumbnail_bytes(workshop_id: str, workshop_url: str) -> bytes:
    """
    Najpierw próbuje oficjalnego endpointu Steam:
    ISteamRemoteStorage/GetPublishedFileDetails/v1

    Fallback: próbuje wyciągnąć miniaturę z HTML strony Workshop.
    """
    image_url = get_preview_url_from_steam_api(workshop_id)
    if not image_url:
        image_url = get_workshop_thumbnail_url_from_html(workshop_url)

    if not image_url:
        return b""

    req = urllib.request.Request(
        image_url,
        headers={
            "User-Agent": "Mozilla/5.0 Arma3PresetMerger/1.1",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            "Referer": workshop_url,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        return response.read(3_000_000)


def get_preview_url_from_steam_api(workshop_id: str) -> str:
    """
    Publiczny endpoint Steam Workshop po publishedfileid.
    Nie wymaga klucza API dla publicznych wpisów Workshop.
    """
    endpoint = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
    body = urllib.parse.urlencode(
        {
            "itemcount": "1",
            "publishedfileids[0]": workshop_id,
            "format": "json",
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "User-Agent": "Mozilla/5.0 Arma3PresetMerger/1.1",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json,text/plain,*/*",
        },
    )

    with urllib.request.urlopen(req, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8", errors="replace"))

    details = payload.get("response", {}).get("publishedfiledetails", [])
    if not details:
        return ""

    first = details[0] or {}
    return (
        first.get("preview_url")
        or first.get("file_url")
        or first.get("hcontent_preview")
        or ""
    )


def get_workshop_thumbnail_url_from_html(workshop_url: str) -> str:
    """
    Awaryjne pobranie miniaturki ze strony Workshop.
    Steam potrafi zmieniać HTML, dlatego regexy są celowo bardziej tolerancyjne.
    """
    req = urllib.request.Request(
        workshop_url,
        headers={
            "User-Agent": "Mozilla/5.0 Arma3PresetMerger/1.1",
            "Accept": "text/html,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        page = response.read(2_000_000).decode("utf-8", errors="ignore")

    patterns = [
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<img[^>]+id=["\']previewImage["\'][^>]+src=["\']([^"\']+)["\']',
        r'<img[^>]+src=["\']([^"\']+)["\'][^>]+id=["\']previewImage["\']',
        r'<img[^>]+class=["\'][^"\']*workshopItemPreviewImage[^"\']*["\'][^>]+src=["\']([^"\']+)["\']',
        r'<img[^>]+src=["\']([^"\']+)["\'][^>]+class=["\'][^"\']*workshopItemPreviewImage[^"\']*["\']',
    ]

    for pattern in patterns:
        match = re.search(pattern, page, re.IGNORECASE)
        if match:
            return html.unescape(match.group(1))

    return ""


class DropArea(QFrame):
    files_dropped = Signal(list)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setMinimumHeight(105)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet(
            """
            QFrame {
                border: 2px dashed #777;
                border-radius: 10px;
                background: #202020;
            }
            QLabel {
                color: #d0d0d0;
                font-size: 14px;
            }
            """
        )

        layout = QVBoxLayout(self)
        label = QLabel("Przeciągnij tutaj presety HTML z Arma 3 Launchera")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub = QLabel("Możesz wrzucić więcej niż 2 pliki naraz")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet("color: #999; font-size: 12px; border: none;")
        label.setStyleSheet("border: none;")

        layout.addStretch(1)
        layout.addWidget(label)
        layout.addWidget(sub)
        layout.addStretch(1)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            has_html = any(
                Path(url.toLocalFile()).suffix.lower() in {".html", ".htm"}
                for url in event.mimeData().urls()
            )
            if has_html:
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = []
        for url in event.mimeData().urls():
            file_path = Path(url.toLocalFile())
            if file_path.is_file() and file_path.suffix.lower() in {".html", ".htm"}:
                paths.append(str(file_path))

        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class DraggableGeneratedFile(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.generated_path: Optional[Path] = None
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumHeight(86)

        layout = QVBoxLayout(self)
        self.title = QLabel()
        self.title.setStyleSheet("color: #ddd; font-weight: 600;")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle = QLabel()
        self.subtitle.setStyleSheet("color: #aaa;")
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        self.set_generated_path(None)

    def set_generated_path(self, path: Optional[Path]) -> None:
        self.generated_path = path
        if path is None:
            self.title.setText("Brak wygenerowanego pliku")
            self.subtitle.setText("Po kliknięciu „Generuj” pojawi się tutaj plik do przeciągnięcia.")
            self.setStyleSheet(
                """
                QFrame {
                    border: 1px solid #555;
                    border-radius: 8px;
                    background: #181818;
                }
                QLabel {
                    border: none;
                }
                """
            )
            return

        self.title.setText(path.name)
        self.subtitle.setText("Przeciągnij ten kafelek do folderu, na pulpit albo do Arma 3 Launchera.")
        self.setStyleSheet(
            """
            QFrame {
                border: 2px solid #D18F21;
                border-radius: 8px;
                background: #241b10;
            }
            QLabel {
                border: none;
            }
            """
        )

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self.generated_path or not self.generated_path.exists():
            return

        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.generated_path))])

        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


class ModRow(QFrame):
    def __init__(self, mod: ModEntry, ignored: bool = False) -> None:
        super().__init__()
        self.mod = mod

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)

        self.thumb = QLabel()
        self.thumb.setFixedSize(64, 64)
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setStyleSheet("background: #2b2b2b; color: #aaa; border: 1px solid #444;")
        self.thumb.setText("MOD")

        text_area = QVBoxLayout()
        self.title = QLabel()
        if mod.is_steam:
            self.title.setOpenExternalLinks(True)
            self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        else:
            self.title.setText(html.escape(mod.display_name))
            self.title.setStyleSheet("font-weight: 600; color: #ddd;")

        source = QLabel(self._source_text())
        source.setStyleSheet("color: #aaa; font-size: 11px;")
        source.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        text_area.addWidget(self.title)
        text_area.addWidget(source)
        text_area.addStretch(1)

        layout.addWidget(self.thumb)
        layout.addLayout(text_area, 1)

        self.ignore_checkbox = QCheckBox("Ignoruj")
        self.ignore_checkbox.setToolTip("Pomiń ten mod podczas generowania presetu.")
        self.ignore_checkbox.setChecked(ignored)
        self.ignore_checkbox.toggled.connect(self.set_ignored_style)
        layout.addWidget(self.ignore_checkbox)
        self.set_ignored_style(ignored)

    def set_ignored_style(self, ignored: bool) -> None:
        self.setStyleSheet(
            "ModRow { background-color: #6b2528; border-radius: 6px; }"
            "QCheckBox { color: #fff; }" if ignored else ""
        )
        if self.mod.is_steam:
            name = html.escape(self.mod.display_name)
            link = html.escape(self.mod.link, quote=True)
            link_style = ' style="color: #fff;"' if ignored else ""
            self.title.setText(f'<a href="{link}"{link_style}>{name}</a>')

    def _source_text(self) -> str:
        if self.mod.is_steam:
            wid = self.mod.workshop_id
            return f"Steam Workshop ID: {wid}" if wid else "Steam Workshop"
        return f"Lokalny mod: {self.mod.local_meta or 'brak linku'}"

    def set_thumbnail(self, image_bytes: bytes) -> None:
        pixmap = QPixmap()
        if pixmap.loadFromData(image_bytes):
            self.thumb.setPixmap(
                pixmap.scaled(
                    64,
                    64,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

    def set_thumbnail_failed(self, reason: str) -> None:
        self.thumb.setText("BRAK")
        self.thumb.setToolTip(f"Nie udało się pobrać miniaturki:\n{reason}")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()

        self.setWindowTitle("Arma 3 Preset Merger")
        self.resize(1180, 760)

        self.files: list[Path] = []
        self.mods: list[ModEntry] = []
        self.ignored_mod_keys: set[str] = set()
        self.duplicates = 0
        self.thumb_cache: dict[str, bytes] = {}
        self.mod_rows_by_workshop_id: dict[str, list[ModRow]] = {}
        self.thumb_loader: Optional[ThumbBatchLoader] = None

        root = QWidget()
        self.setCentralWidget(root)
        root_layout = QVBoxLayout(root)

        header = QLabel("Arma 3 Preset Merger")
        header.setStyleSheet("font-size: 22px; font-weight: 700;")
        root_layout.addWidget(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root_layout.addWidget(splitter, 1)

        left = QWidget()
        left_layout = QVBoxLayout(left)

        self.drop_area = DropArea()
        self.drop_area.files_dropped.connect(self.add_files)
        left_layout.addWidget(self.drop_area)

        button_row = QHBoxLayout()
        self.btn_add = QPushButton("Dodaj pliki")
        self.btn_remove = QPushButton("Usuń zaznaczone")
        self.btn_clear = QPushButton("Wyczyść")
        button_row.addWidget(self.btn_add)
        button_row.addWidget(self.btn_remove)
        button_row.addWidget(self.btn_clear)
        left_layout.addLayout(button_row)

        self.file_list = QListWidget()
        left_layout.addWidget(QLabel("Wczytane pliki:"))
        left_layout.addWidget(self.file_list, 1)

        self.btn_generate = QPushButton("Generuj połączony preset")
        self.btn_generate.setMinimumHeight(38)
        self.btn_generate.setStyleSheet("font-weight: 700;")
        left_layout.addWidget(self.btn_generate)

        self.generated_file = DraggableGeneratedFile()
        left_layout.addWidget(self.generated_file)

        self.status = QLabel("Dodaj presety HTML, żeby zobaczyć listę modów.")
        self.status.setStyleSheet("color: #aaa;")
        left_layout.addWidget(self.status)

        right = QWidget()
        right_layout = QVBoxLayout(right)

        self.mods_header = QLabel("Mody: 0")
        self.mods_header.setStyleSheet("font-size: 16px; font-weight: 700;")
        right_layout.addWidget(self.mods_header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.mods_container = QWidget()
        self.mods_layout = QVBoxLayout(self.mods_container)
        self.mods_layout.addStretch(1)
        self.scroll.setWidget(self.mods_container)
        right_layout.addWidget(self.scroll, 1)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([420, 760])

        self.btn_add.clicked.connect(self.pick_files)
        self.btn_remove.clicked.connect(self.remove_selected_files)
        self.btn_clear.clicked.connect(self.clear_all)
        self.btn_generate.clicked.connect(self.generate_preset)

    def pick_files(self) -> None:
        selected, _ = QFileDialog.getOpenFileNames(
            self,
            "Wybierz presety HTML",
            "",
            "Arma 3 preset HTML (*.html *.htm);;Wszystkie pliki (*.*)",
        )
        if selected:
            self.add_files(selected)

    def add_files(self, paths: list[str]) -> None:
        changed = False
        known = {str(path.resolve()).casefold() for path in self.files}

        for raw in paths:
            path = Path(raw)
            if not path.is_file() or path.suffix.lower() not in {".html", ".htm"}:
                continue

            resolved = path.resolve()
            key = str(resolved).casefold()
            if key in known:
                continue

            self.files.append(resolved)
            known.add(key)
            changed = True

        if changed:
            self.refresh_file_list()
            self.reload_mods()

    def refresh_file_list(self) -> None:
        self.file_list.clear()
        for path in self.files:
            item = QListWidgetItem(path.name)
            item.setToolTip(str(path))
            self.file_list.addItem(item)

    def remove_selected_files(self) -> None:
        selected_rows = sorted((idx.row() for idx in self.file_list.selectedIndexes()), reverse=True)
        if not selected_rows:
            return

        for row in selected_rows:
            del self.files[row]

        self.refresh_file_list()
        self.reload_mods()

    def clear_all(self) -> None:
        self.files.clear()
        self.mods.clear()
        self.ignored_mod_keys.clear()
        self.duplicates = 0
        self.refresh_file_list()
        self.refresh_mod_list()
        self.generated_file.set_generated_path(None)
        self.status.setText("Wyczyszczono listę.")

    def reload_mods(self) -> None:
        try:
            self.mods, per_file_count, self.duplicates = merge_mods(self.files)
        except Exception as exc:
            QMessageBox.critical(self, "Błąd wczytywania", f"Nie udało się wczytać presetów:\n\n{exc}")
            return

        self.ignored_mod_keys.intersection_update(mod.key for mod in self.mods)
        self.generated_file.set_generated_path(None)
        self.refresh_mod_list()
        total_read = sum(per_file_count.values())
        self.status.setText(
            f"Wczytano plików: {len(self.files)} | modów przed deduplikacją: {total_read} | "
            f"unikalne: {len(self.mods)} | duplikaty: {self.duplicates}"
        )

    def clear_mod_widgets(self) -> None:
        while self.mods_layout.count():
            item = self.mods_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

    def refresh_mod_list(self) -> None:
        self.clear_mod_widgets()
        self.mod_rows_by_workshop_id.clear()
        self.update_mods_header()

        if not self.mods:
            empty = QLabel("Brak modów do pokazania.")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet("color: #888;")
            self.mods_layout.addWidget(empty)
            self.mods_layout.addStretch(1)
            return

        pending: dict[str, str] = {}

        for mod in self.mods:
            key = mod.key
            row = ModRow(mod, ignored=key in self.ignored_mod_keys)
            row.ignore_checkbox.toggled.connect(
                lambda ignored, mod_key=key: self.set_mod_ignored(mod_key, ignored)
            )
            self.mods_layout.addWidget(row)

            wid = mod.workshop_id
            if wid and wid in self.thumb_cache:
                row.set_thumbnail(self.thumb_cache[wid])
            elif wid and mod.is_steam:
                self.mod_rows_by_workshop_id.setdefault(wid, []).append(row)
                pending[wid] = mod.link

        self.mods_layout.addStretch(1)
        self.start_thumbnail_loader(list(pending.items()))

    def update_mods_header(self) -> None:
        self.mods_header.setText(
            f"Mody: {len(self.mods)} unikalne    |    Ignorowane: {len(self.ignored_mod_keys)}"
            f"    |    Duplikaty usunięte: {self.duplicates}"
        )

    def set_mod_ignored(self, key: str, ignored: bool) -> None:
        if ignored:
            self.ignored_mod_keys.add(key)
        else:
            self.ignored_mod_keys.discard(key)
        self.update_mods_header()

        if self.generated_file.generated_path is not None:
            self.generated_file.set_generated_path(None)
            self.status.setText("Zmieniono listę modów. Wygeneruj preset ponownie.")

    def start_thumbnail_loader(self, items: list[tuple[str, str]]) -> None:
        if not items:
            return

        if self.thumb_loader and self.thumb_loader.isRunning():
            self.thumb_loader.requestInterruption()
            self.thumb_loader.quit()
            self.thumb_loader.wait(1000)

        self.thumb_loader = ThumbBatchLoader(items)
        self.thumb_loader.loaded.connect(self.on_thumbnail_loaded)
        self.thumb_loader.failed.connect(self.on_thumbnail_failed)
        self.thumb_loader.start()

    def on_thumbnail_loaded(self, workshop_id: str, data: bytes) -> None:
        self.thumb_cache[workshop_id] = data
        for row in self.mod_rows_by_workshop_id.get(workshop_id, []):
            row.set_thumbnail(data)

    def on_thumbnail_failed(self, workshop_id: str, reason: str) -> None:
        for row in self.mod_rows_by_workshop_id.get(workshop_id, []):
            row.set_thumbnail_failed(reason)

    def generate_preset(self) -> None:
        if not self.mods:
            QMessageBox.warning(self, "Brak modów", "Najpierw dodaj przynajmniej jeden preset HTML.")
            return

        included_mods = [mod for mod in self.mods if mod.key not in self.ignored_mod_keys]
        if not included_mods:
            QMessageBox.warning(self, "Brak modów do eksportu", "Odznacz „Ignoruj” przy co najmniej jednym modzie.")
            return

        html_text = build_arma_html(included_mods, title="Arma 3 Mods")
        temp_dir = Path(tempfile.gettempdir()) / "arma3_preset_merger"
        temp_dir.mkdir(parents=True, exist_ok=True)

        output_path = temp_dir / "arma3_mods_merged.html"
        output_path.write_text(html_text, encoding="utf-8")

        self.generated_file.set_generated_path(output_path)
        self.status.setText(
            f"Wygenerowano plik tymczasowy: {output_path} | "
            f"mody: {len(included_mods)} | usunięte duplikaty: {self.duplicates}"
        )

    def closeEvent(self, event) -> None:
        if self.thumb_loader and self.thumb_loader.isRunning():
            self.thumb_loader.requestInterruption()
            self.thumb_loader.quit()
            self.thumb_loader.wait(1000)
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Arma 3 Preset Merger")

    win = MainWindow()
    win.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
