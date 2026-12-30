# -*- coding: utf-8 -*-
"""
Arma 3 Preset Merger GUI
Łączy wiele presetów HTML z Arma 3 Launchera, usuwa duplikaty i generuje jeden importowalny preset.

Wymagania:
    pip install PySide6

Uruchomienie:
    python arma3_preset_merger_gui.pyw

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
import os
import re
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from threading import Lock
from typing import Callable, Iterable, Optional

if sys.platform == "win32":
    # PySide6 6.12.1 can leave the Shiboken DLL unloaded when importing QtCore.
    import shiboken6  # noqa: F401

from PySide6 import QtCore
from PySide6.QtCore import (
    QByteArray,
    QBuffer,
    QEvent,
    QMimeData,
    QObject,
    QSaveFile,
    QSize,
    QStandardPaths,
    QThreadPool,
    QTimer,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import QDrag, QDragEnterEvent, QDropEvent, QImage, QImageReader, QMouseEvent, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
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

if sys.platform == "win32":
    # Some Windows wheels resolve the plugin directory one level above PySide6.
    QApplication.addLibraryPath(str(Path(QtCore.__file__).parent / "plugins"))


WORKSHOP_ID_RE = re.compile(r"(?:id=|/sharedfiles/filedetails/\?id=)(\d+)", re.IGNORECASE)
STEAM_DETAILS_URL = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
WORKSHOP_PAGE_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
THUMBNAIL_SIZE = 64
THUMBNAIL_CACHE_BYTES = 64 * 1024 * 1024
THUMBNAIL_CONCURRENCY = 4
STEAM_BATCH_SIZE = 50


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


class ThumbnailCache:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.lock = Lock()
        self.writes_until_prune = 1

    def read(self, workshop_id: str) -> QImage:
        path = self.directory / f"{workshop_id}.png"
        reader = QImageReader(str(path), b"png")
        size = reader.size()
        if size.isEmpty() or max(size.width(), size.height()) > THUMBNAIL_SIZE:
            return QImage()

        image = reader.read()
        if not image.isNull():
            try:
                os.utime(path, None)
            except OSError:
                pass
        return image

    def write(self, workshop_id: str, image: QImage) -> None:
        with self.lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                return

            file = QSaveFile(str(self.directory / f"{workshop_id}.png"))
            if not file.open(QSaveFile.OpenModeFlag.WriteOnly):
                return
            if not image.save(file, "PNG"):
                file.cancelWriting()
                return
            if not file.commit():
                return

            self.writes_until_prune -= 1
            if self.writes_until_prune == 0:
                self.prune()
                self.writes_until_prune = 32

    def prune(self) -> None:
        entries: list[tuple[int, int, Path]] = []
        try:
            for path in self.directory.glob("*.png"):
                try:
                    stat = path.stat()
                    entries.append((stat.st_mtime_ns, stat.st_size, path))
                except OSError:
                    continue
        except OSError:
            return

        total_bytes = sum(size for _, size, _ in entries)
        for _, size, path in sorted(entries):
            if total_bytes <= THUMBNAIL_CACHE_BYTES:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total_bytes -= size


def decode_thumbnail(data: bytes) -> QImage:
    encoded = QByteArray(data)
    buffer = QBuffer(encoded)
    buffer.open(QBuffer.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    size = reader.size()
    if size.isEmpty() or size.width() * size.height() > 16_000_000:
        return QImage()
    if max(size.width(), size.height()) > THUMBNAIL_SIZE:
        size.scale(QSize(THUMBNAIL_SIZE, THUMBNAIL_SIZE), Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(size.expandedTo(QSize(1, 1)))
    return reader.read()


def image_url(value: object, base_url: str = "") -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    parsed = QUrl(base_url).resolved(QUrl(value.strip()))
    if parsed.isValid() and parsed.scheme() in {"http", "https"} and parsed.host():
        return parsed.toString()
    return ""


def preview_urls_from_steam(data: bytes) -> dict[str, str]:
    try:
        details = json.loads(data)["response"]["publishedfiledetails"]
    except (ValueError, KeyError, TypeError):
        return {}

    urls: dict[str, str] = {}
    if isinstance(details, list):
        for entry in details:
            if isinstance(entry, dict) and str(entry.get("result", 1)) == "1":
                url = image_url(entry.get("preview_url"))
                if url:
                    urls[str(entry.get("publishedfileid"))] = url
    return urls


WORKSHOP_PREVIEW_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<img[^>]+id=["\']previewImage["\'][^>]+src=["\']([^"\']+)["\']',
        r'<img[^>]+src=["\']([^"\']+)["\'][^>]+id=["\']previewImage["\']',
        r'<img[^>]+class=["\'][^"\']*workshopItemPreviewImage[^"\']*["\'][^>]+src=["\']([^"\']+)["\']',
        r'<img[^>]+src=["\']([^"\']+)["\'][^>]+class=["\'][^"\']*workshopItemPreviewImage[^"\']*["\']',
    )
]


def preview_url_from_html(data: bytes, page_url: str) -> str:
    page = data.decode("utf-8", errors="replace")
    for pattern in WORKSHOP_PREVIEW_PATTERNS:
        match = pattern.search(page)
        if match:
            url = image_url(html.unescape(match.group(1)), page_url)
            if url:
                return url
    return ""


class ThumbnailWorkSignals(QObject):
    finished = Signal(str, QImage, bool)


def load_thumbnail_image(
    cache: ThumbnailCache, signals: ThumbnailWorkSignals, workshop_id: str, data: bytes | None
) -> None:
    if data is None:
        image = cache.read(workshop_id)
    else:
        image = decode_thumbnail(data)
        if not image.isNull():
            cache.write(workshop_id, image)
    signals.finished.emit(workshop_id, image, data is not None)


class ThumbnailLoader(QObject):
    loaded = Signal(str, QImage)
    failed = Signal(str, str)

    def __init__(self, cache: ThumbnailCache, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.cache = cache
        self.network = QNetworkAccessManager(self)
        self.work_signals = ThumbnailWorkSignals()
        self.work_signals.finished.connect(self.image_finished, Qt.ConnectionType.QueuedConnection)
        self.items: dict[str, None] = {}
        self.image_work: set[str] = set()
        self.cache_misses: set[str] = set()
        self.preview_urls: dict[str, str] = {}
        self.transfers: dict[str, QNetworkReply] = {}
        self.details_reply: QNetworkReply | None = None
        self.details_ids: list[str] = []

    def set_items(self, workshop_ids: Iterable[str]) -> None:
        self.items = dict.fromkeys(workshop_ids)
        self.cache_misses.intersection_update(self.items)
        self.preview_urls = {key: value for key, value in self.preview_urls.items() if key in self.items}
        for workshop_id in self.transfers.keys() - self.items.keys():
            self.transfers.pop(workshop_id).abort()
        if self.details_reply is not None and not any(key in self.items for key in self.details_ids):
            reply = self.details_reply
            self.details_reply = None
            self.details_ids = []
            reply.abort()
        self.pump()

    def pump(self) -> None:
        for workshop_id in self.items:
            if len(self.image_work) >= THUMBNAIL_CONCURRENCY:
                break
            if workshop_id not in self.image_work and workshop_id not in self.cache_misses:
                self.start_image_work(workshop_id)

        for workshop_id in self.items:
            if len(self.transfers) + len(self.image_work) >= THUMBNAIL_CONCURRENCY:
                break
            if (
                workshop_id in self.preview_urls
                and workshop_id not in self.transfers
                and workshop_id not in self.image_work
            ):
                self.request_preview(workshop_id, self.preview_urls[workshop_id])

        if self.details_reply is None:
            batch = [key for key in self.items if key not in self.preview_urls][:STEAM_BATCH_SIZE]
            # Utwórz jedną paczkę po sprawdzeniu dysku dla tej grupy.
            if batch and self.cache_misses.issuperset(batch):
                self.request_details(batch)

    def start_image_work(self, workshop_id: str, data: bytes | None = None) -> None:
        self.image_work.add(workshop_id)
        QThreadPool.globalInstance().start(
            partial(load_thumbnail_image, self.cache, self.work_signals, workshop_id, data)
        )

    def image_finished(self, workshop_id: str, image: QImage, from_download: bool) -> None:
        self.image_work.discard(workshop_id)
        if workshop_id in self.items:
            if not image.isNull() or from_download:
                self.finish_image(workshop_id, image, "Niepoprawny format miniaturki")
            else:
                self.cache_misses.add(workshop_id)
        self.pump()

    def finish_image(self, workshop_id: str, image: QImage, error: str) -> None:
        self.items.pop(workshop_id, None)
        self.preview_urls.pop(workshop_id, None)
        self.cache_misses.discard(workshop_id)
        if image.isNull():
            self.failed.emit(workshop_id, error)
        else:
            self.loaded.emit(workshop_id, image)

    def request_details(self, workshop_ids: list[str]) -> None:
        fields = {"itemcount": str(len(workshop_ids)), "format": "json"}
        fields.update({f"publishedfileids[{i}]": key for i, key in enumerate(workshop_ids)})
        self.details_ids = workshop_ids
        self.details_reply = self.request(
            STEAM_DETAILS_URL,
            "application/json",
            2_000_000,
            self.details_finished,
            body=urllib.parse.urlencode(fields).encode("ascii"),
        )

    def details_finished(self, reply: QNetworkReply, data: bytes, _error: str) -> None:
        if reply is not self.details_reply:
            return
        urls = preview_urls_from_steam(data)
        for workshop_id in self.details_ids:
            if workshop_id in self.items:
                self.preview_urls[workshop_id] = urls.get(workshop_id, "")
        self.details_ids = []
        self.details_reply = None
        self.pump()

    def request_preview(self, workshop_id: str, url: str) -> None:
        page_url = WORKSHOP_PAGE_URL.format(workshop_id=workshop_id)
        self.transfers[workshop_id] = self.request(
            url or page_url,
            "image/*" if url else "text/html",
            3_000_000 if url else 2_000_000,
            partial(self.preview_finished, workshop_id, not url),
            referer=page_url if url else "",
        )

    def preview_finished(
        self, workshop_id: str, is_page: bool, reply: QNetworkReply, data: bytes, error: str
    ) -> None:
        if self.transfers.get(workshop_id) is not reply:
            return
        del self.transfers[workshop_id]
        if not data:
            self.finish_image(workshop_id, QImage(), error or "Pusta odpowiedź serwera")
        elif is_page:
            url = preview_url_from_html(data, reply.url().toString())
            if url:
                self.preview_urls[workshop_id] = url
            else:
                self.finish_image(workshop_id, QImage(), "Brak adresu miniaturki")
        else:
            self.start_image_work(workshop_id, data)
        self.pump()

    def request(
        self,
        url: str,
        accept: str,
        size_limit: int,
        finished: Callable[[QNetworkReply, bytes, str], None],
        *,
        body: bytes | None = None,
        referer: str = "",
    ) -> QNetworkReply:
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b"User-Agent", b"Mozilla/5.0 Arma3PresetMerger/1.1")
        request.setRawHeader(b"Accept", accept.encode("ascii"))
        if referer:
            request.setRawHeader(b"Referer", QUrl(referer).toEncoded())
        if body is None:
            reply = self.network.get(request)
        else:
            request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/x-www-form-urlencoded")
            reply = self.network.post(request, QByteArray(body))

        # Zegar obejmuje także odpowiedzi przesyłane bardzo powoli.
        deadline = QTimer(reply)
        deadline.setSingleShot(True)
        reply.setReadBufferSize(size_limit + 1)

        def finish() -> None:
            deadline.stop()
            error = reply.errorString() if reply.error() != QNetworkReply.NetworkError.NoError else ""
            data = bytes(reply.readAll()) if not error else b""
            if len(data) > size_limit:
                data, error = b"", "Odpowiedź przekracza dozwolony rozmiar"
            try:
                finished(reply, data, error)
            finally:
                reply.deleteLater()

        def check_size() -> None:
            if reply.bytesAvailable() > size_limit:
                reply.abort()

        reply.readyRead.connect(check_size)
        reply.finished.connect(finish)
        deadline.timeout.connect(reply.abort)
        deadline.start(8_000)
        return reply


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
        label.setWordWrap(True)
        sub = QLabel("Możesz wrzucić więcej niż 2 pliki naraz")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setWordWrap(True)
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
        self.subtitle.setWordWrap(True)

        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        self.set_generated_path(None)

    def set_generated_path(self, path: Optional[Path]) -> None:
        self.generated_path = path
        self.setToolTip(str(path) if path is not None else "")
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
        self.workshop_id = mod.workshop_id
        self.search_text = normalize_text(f"{mod.display_name} {self.workshop_id}")
        self.thumbnail_pending = bool(self.workshop_id and mod.is_steam)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)

        self.thumb = QLabel()
        self.thumb.setFixedSize(THUMBNAIL_SIZE, THUMBNAIL_SIZE)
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
            return f"Steam Workshop ID: {self.workshop_id}" if self.workshop_id else "Steam Workshop"
        return f"Lokalny mod: {self.mod.local_meta or 'brak linku'}"

    def set_thumbnail(self, image: QImage) -> None:
        self.thumbnail_pending = False
        self.thumb.setPixmap(QPixmap.fromImage(image))

    def set_thumbnail_failed(self, reason: str) -> None:
        self.thumbnail_pending = False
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
        self.mod_rows: list[ModRow] = []
        self.visible_mod_rows: list[ModRow] = []
        self.mod_rows_by_workshop_id: dict[str, list[ModRow]] = {}
        cache_root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        cache_dir = Path(cache_root or Path(tempfile.gettempdir()) / "arma3_preset_merger") / "workshop-thumbnails"
        self.thumbnail_loader = ThumbnailLoader(ThumbnailCache(cache_dir), self)
        self.thumbnail_loader.loaded.connect(self.on_thumbnail_loaded)
        self.thumbnail_loader.failed.connect(self.on_thumbnail_failed)
        self.thumbnail_timer = QTimer(self)
        self.thumbnail_timer.setSingleShot(True)
        self.thumbnail_timer.setInterval(15)
        self.thumbnail_timer.timeout.connect(self.request_visible_thumbnails)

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
        self.status.setWordWrap(True)
        left_layout.addWidget(self.status)

        right = QWidget()
        right_layout = QVBoxLayout(right)

        self.mods_header = QLabel("Mody: 0")
        self.mods_header.setStyleSheet("font-size: 16px; font-weight: 700;")
        self.mods_header.setWordWrap(True)
        right_layout.addWidget(self.mods_header)

        self.mod_search = QLineEdit()
        self.mod_search.setPlaceholderText("Szukaj po nazwie lub Workshop ID")
        self.mod_search.setAccessibleName("Szukaj modów")
        self.mod_search.setClearButtonEnabled(True)
        self.mod_search.textChanged.connect(self.filter_mods)
        right_layout.addWidget(self.mod_search)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.mods_container = QWidget()
        self.mods_layout = QVBoxLayout(self.mods_container)
        self.mods_empty = QLabel("Brak modów do pokazania.")
        self.mods_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mods_empty.setStyleSheet("color: #888;")
        self.mods_layout.addWidget(self.mods_empty)
        self.mods_layout.addStretch(1)
        self.scroll.setWidget(self.mods_container)
        self.scroll.viewport().installEventFilter(self)
        scroll_bar = self.scroll.verticalScrollBar()
        scroll_bar.valueChanged.connect(self.schedule_thumbnails)
        scroll_bar.rangeChanged.connect(self.schedule_thumbnails)
        right_layout.addWidget(self.scroll, 1)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([420, 760])

        self.btn_add.clicked.connect(self.pick_files)
        self.btn_remove.clicked.connect(self.remove_selected_files)
        self.btn_clear.clicked.connect(self.clear_all)
        self.btn_generate.clicked.connect(self.generate_preset)
        self.update_mods_header()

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
        self.mod_search.clear()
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

    def refresh_mod_list(self) -> None:
        for row in self.mod_rows:
            row.hide()
            self.mods_layout.removeWidget(row)
            row.deleteLater()
        self.mod_rows.clear()
        self.mod_rows_by_workshop_id.clear()
        for mod in self.mods:
            key = mod.key
            row = ModRow(mod, ignored=key in self.ignored_mod_keys)
            row.ignore_checkbox.toggled.connect(
                lambda ignored, mod_key=key: self.set_mod_ignored(mod_key, ignored)
            )
            self.mods_layout.insertWidget(len(self.mod_rows), row)
            self.mod_rows.append(row)
            if row.thumbnail_pending:
                self.mod_rows_by_workshop_id.setdefault(row.workshop_id, []).append(row)
        self.filter_mods(self.mod_search.text())

    def filter_mods(self, query: str) -> None:
        tokens = normalize_text(query).split()
        self.visible_mod_rows = []
        for row in self.mod_rows:
            matches = all(token in row.search_text for token in tokens)
            row.setVisible(matches)
            if matches:
                self.visible_mod_rows.append(row)
        self.mods_empty.setText("Brak wyników wyszukiwania." if self.mods else "Brak modów do pokazania.")
        self.mods_empty.setVisible(not self.visible_mod_rows)
        self.scroll.verticalScrollBar().setValue(0)
        self.update_mods_header()
        self.schedule_thumbnails()

    def update_mods_header(self) -> None:
        matches = ""
        if self.mod_search.text().strip():
            matches = f"    |    Wyniki: {len(self.visible_mod_rows)}"
        self.mods_header.setText(
            f"Mody: {len(self.mods)} unikalne    |    Ignorowane: {len(self.ignored_mod_keys)}"
            f"    |    Duplikaty usunięte: {self.duplicates}{matches}"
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

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.schedule_thumbnails()
        return super().eventFilter(watched, event)

    def schedule_thumbnails(self) -> None:
        if not self.thumbnail_timer.isActive():
            self.thumbnail_timer.start()

    def request_visible_thumbnails(self) -> None:
        if not self.scroll.viewport().isVisible():
            self.thumbnail_loader.set_items([])
            return

        top = self.scroll.verticalScrollBar().value()
        bottom = top + self.scroll.viewport().height()
        rows = self.visible_mod_rows
        first = 0
        while first < len(rows) and rows[first].geometry().bottom() < top:
            first += 1
        last = first
        while last < len(rows) and rows[last].y() < bottom:
            last += 1
        nearby_rows = rows[first:last + 2] + rows[max(0, first - 2):first]
        self.thumbnail_loader.set_items(row.workshop_id for row in nearby_rows if row.thumbnail_pending)

    def on_thumbnail_loaded(self, workshop_id: str, image: QImage) -> None:
        for row in self.mod_rows_by_workshop_id.get(workshop_id, []):
            row.set_thumbnail(image)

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
            f"Wygenerowano plik tymczasowy | mody: {len(included_mods)} | "
            f"usunięte duplikaty: {self.duplicates}"
        )

    def closeEvent(self, event) -> None:
        self.thumbnail_timer.stop()
        self.thumbnail_loader.set_items([])
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Arma 3 Preset Merger")

    win = MainWindow()
    win.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
