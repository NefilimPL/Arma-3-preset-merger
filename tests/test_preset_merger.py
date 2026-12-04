import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QBuffer, QThreadPool
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

source = Path(__file__).resolve().parents[1] / "arma3_preset_merger_gui.pyw"
loader = importlib.machinery.SourceFileLoader("preset_merger", str(source))
spec = importlib.util.spec_from_loader(loader.name, loader)
merger = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = merger
loader.exec_module(merger)


def image_bytes():
    image = QImage(320, 160, QImage.Format.Format_RGB32)
    image.fill(0xFF427A36)
    data = QByteArray()
    stream = QBuffer(data)
    stream.open(QBuffer.OpenModeFlag.WriteOnly)
    assert image.save(stream, "PNG")
    return bytes(data)


class WorkshopServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), WorkshopHandler)
        self.base_url = f"http://127.0.0.1:{self.server_port}"
        self.posts = []
        self.downloads = []
        self.release_image = Event()
        self.image = image_bytes()


class WorkshopHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        ids = [body[f"publishedfileids[{i}]"][0] for i in range(int(body["itemcount"][0]))]
        self.server.posts.append(ids)
        details = [
            {"publishedfileid": item, "result": 1, "preview_url": f"{self.server.base_url}/image/{item}"}
            for item in reversed(ids)
            if item != "33"
        ]
        self.send_body(json.dumps({"response": {"publishedfiledetails": details}}).encode())

    def do_GET(self):
        self.server.downloads.append(self.path)
        if self.path == "/image/44":
            self.server.release_image.wait(3)
        if self.path == "/workshop/33":
            data = b'<meta property="og:image" content="/image/33">'
        elif self.path.startswith("/image/"):
            data = self.server.image
        else:
            self.send_error(404)
            return
        self.send_body(data)

    def send_body(self, data):
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, *_):
        pass


class PresetMergerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(QThreadPool.globalInstance().waitForDone)
        self.directory = Path(directory.name)

    def wait_for(self, condition):
        for _ in range(250):
            if condition():
                return
            QTest.qWait(20)
        self.assertTrue(condition(), "The expected Qt event did not arrive.")

    def start_server(self):
        server = WorkshopServer()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release_image.set)
        return server

    def test_search_filters_name_and_workshop_id_without_changing_export(self):
        window = merger.MainWindow()
        self.addCleanup(window.close)
        preset = self.directory / "input.html"
        preset.write_text(merger.build_arma_html([
            merger.ModEntry("Żółty pojazd", "Steam", "https://steamcommunity.com/sharedfiles/filedetails/?id=123456"),
            merger.ModEntry("Łódź patrolowa", "Local", "", "boat"),
        ]), encoding="utf-8")
        window.add_files([str(preset)])
        search = window.findChild(QLineEdit)
        self.assertIsNotNone(search)
        search.setText("123456 ŻÓŁTY")
        self.assertFalse(window.mod_rows[0].isHidden())
        self.assertTrue(window.mod_rows[1].isHidden())
        with patch.object(merger.tempfile, "gettempdir", return_value=str(self.directory)):
            window.generate_preset()
        exported = merger.parse_preset_file(window.generated_file.generated_path)
        self.assertEqual([mod.display_name for mod in exported], ["Żółty pojazd", "Łódź patrolowa"])
        search.setText("nieistniejący")
        self.assertTrue(all(row.isHidden() for row in window.mod_rows))
        search.clear()
        self.assertFalse(any(row.isHidden() for row in window.mod_rows))

    def test_scrolling_loads_thumbnails_near_the_viewport(self):
        server = self.start_server()
        with patch.object(merger, "STEAM_DETAILS_URL", server.base_url + "/details"):
            window = merger.MainWindow()
            self.addCleanup(window.close)
            window.thumbnail_loader.cache.directory = self.directory / "cache"
            preset = self.directory / "input.html"
            mods = [
                merger.ModEntry(f"Mod {item}", "Steam", f"https://steamcommunity.com/sharedfiles/filedetails/?id={item}")
                for item in range(1001, 1101)
            ]
            preset.write_text(merger.build_arma_html(mods), encoding="utf-8")
            window.add_files([str(preset)])
            window.show()
            self.wait_for(lambda: not window.mod_rows[0].thumb.pixmap().isNull())
            self.assertEqual(server.posts[0][0], "1001")
            self.assertNotIn("1050", server.posts[0])

            scrollbar = window.scroll.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
            self.wait_for(lambda: not window.mod_rows[-1].thumb.pixmap().isNull())
            self.assertTrue(any("1100" in batch for batch in server.posts))
            self.assertFalse(any("1050" in batch for batch in server.posts))

    def test_caches_scaled_images_and_batches_metadata_with_html_fallback(self):
        server = self.start_server()
        cache = merger.ThumbnailCache(self.directory)
        with patch.object(merger, "STEAM_DETAILS_URL", server.base_url + "/details"), patch.object(
            merger, "WORKSHOP_PAGE_URL", server.base_url + "/workshop/{workshop_id}"
        ):
            thumbnails = merger.ThumbnailLoader(cache)
            received = {}
            failures = []
            thumbnails.loaded.connect(lambda item, image: received.update({item: image.size().toTuple()}))
            thumbnails.failed.connect(lambda item, error: failures.append((item, error)))
            thumbnails.set_items(["11", "22", "33"])
            self.wait_for(lambda: len(received) + len(failures) == 3)
            self.assertEqual(failures, [])
            self.assertEqual(received, {"11": (64, 32), "22": (64, 32), "33": (64, 32)})
            self.assertEqual(server.posts, [["11", "22", "33"]])
            self.assertIn("/workshop/33", server.downloads)

            next_session = merger.ThumbnailLoader(merger.ThumbnailCache(self.directory))
            received.clear()
            next_session.loaded.connect(lambda item, image: received.update({item: image.size().toTuple()}))
            next_session.set_items(["22"])
            self.wait_for(lambda: "22" in received)
            self.assertEqual(received["22"], (64, 32))
            self.assertEqual(server.posts, [["11", "22", "33"]])

    def test_switching_view_abandons_a_slow_download_without_reporting_failure(self):
        server = self.start_server()
        with patch.object(merger, "STEAM_DETAILS_URL", server.base_url + "/details"):
            thumbnails = merger.ThumbnailLoader(merger.ThumbnailCache(self.directory))
            completed = []
            thumbnails.loaded.connect(lambda item, _: completed.append((item, "loaded")))
            thumbnails.failed.connect(lambda item, _: completed.append((item, "failed")))
            thumbnails.set_items(["44"])
            self.wait_for(lambda: "/image/44" in server.downloads)
            thumbnails.set_items(["55"])
            self.wait_for(lambda: completed)
            self.assertFalse(server.release_image.is_set())
            self.assertEqual(completed, [("55", "loaded")])


if __name__ == "__main__":
    unittest.main()
