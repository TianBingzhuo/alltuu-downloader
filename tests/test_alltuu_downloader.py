import asyncio
import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import alltuu_downloader as app


ALBUM_ID = "0123456789abcdef0123456789abcdef"


class DummyProgress:
    def __init__(self):
        self.advanced = 0

    def advance(self, _task_id, amount=1):
        self.advanced += amount


class FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.headers = headers or {"Content-Type": "image/jpeg"}
        self.content = FakeContent([body])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def get(self, _url, timeout=None):
        self.calls += 1
        return self.response


class UrlValidationTests(unittest.TestCase):
    def test_accepts_alltuu_https_url(self):
        url = f"https://m.alltuu.com/album/{ALBUM_ID}/?menu=live"
        self.assertEqual(app.parse_alltuu_url(url), ALBUM_ID)

    def test_accepts_bare_album_id(self):
        self.assertEqual(app.parse_alltuu_url(ALBUM_ID.upper()), ALBUM_ID)

    def test_rejects_non_alltuu_host(self):
        url = f"https://example.com/album/{ALBUM_ID}/"
        with self.assertRaises(ValueError):
            app.parse_alltuu_url(url)

    def test_rejects_insecure_url(self):
        url = f"http://m.alltuu.com/album/{ALBUM_ID}/"
        with self.assertRaises(ValueError):
            app.parse_alltuu_url(url)


class FilesystemTests(unittest.TestCase):
    def test_sanitizes_traversal_and_reserved_names(self):
        self.assertEqual(app.sanitize_component("..", "fallback"), "fallback")
        self.assertEqual(app.sanitize_component("CON.txt", "fallback"), "_CON.txt")
        self.assertEqual(app.sanitize_component("a/b:c.jpg", "fallback"), "a_b_c.jpg")

    def test_output_directory_stays_below_base(self):
        with tempfile.TemporaryDirectory() as directory:
            output = app.resolve_output_directory(directory, "..", ALBUM_ID)
            self.assertEqual(output.parent, Path(directory).resolve())
            self.assertNotEqual(output, Path(directory).resolve().parent)

    def test_duplicate_names_are_deterministic(self):
        photos = [
            {"name": "same.jpg", "id": 10},
            {"name": "same.jpg", "id": 20},
            {"name": "unique.jpg", "id": 30},
        ]
        names = [name for _, name in app.prepare_download_items(photos)]
        self.assertEqual(names, ["same_10.jpg", "same_20.jpg", "unique.jpg"])


class RetryTests(unittest.TestCase):
    def test_retry_after_seconds(self):
        self.assertEqual(app.retry_after_seconds("3"), 3.0)
        self.assertIsNone(app.retry_after_seconds("not-a-date"))


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_and_finalizes_download(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            body = b"\xff\xd8" + b"x" * 200
            session = FakeSession(FakeResponse(body=body))
            progress = DummyProgress()
            result = await app.download_single(
                session=session,
                photo={"originalUrl": "https://cdn.example/image.jpg"},
                target_name="image.jpg",
                output_dir=output,
                progress=progress,
                task_id=1,
                semaphore=asyncio.Semaphore(1),
                max_retries=1,
                request_timeout=10,
                request_delay=0,
            )
            self.assertEqual(result["status"], "downloaded")
            self.assertTrue((output / "image.jpg").exists())
            self.assertFalse((output / "image.jpg.part").exists())
            self.assertEqual(progress.advanced, len(body))

    async def test_resume_skips_existing_target(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "image.jpg").write_bytes(b"x" * 200)
            session = FakeSession(FakeResponse(body=b"unused"))
            progress = DummyProgress()
            result = await app.download_single(
                session=session,
                photo={"originalUrl": "https://cdn.example/image.jpg"},
                target_name="image.jpg",
                output_dir=output,
                progress=progress,
                task_id=1,
                semaphore=asyncio.Semaphore(1),
                max_retries=1,
                request_timeout=10,
                request_delay=0,
            )
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(session.calls, 0)
            self.assertEqual(progress.advanced, 0)


class BatchProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)

    async def run_batch(self, photos, responses):
        log = io.StringIO()
        console = app.Console(file=log, width=120, force_terminal=False)
        with ExitStack() as stack:
            stack.enter_context(patch.object(app, "console", console))
            clock = stack.enter_context(patch.object(app, "time"))
            stack.enter_context(patch.object(app, "RETRY_DELAY", 0))
            stack.enter_context(patch.object(app.aiohttp, "TCPConnector"))
            client = stack.enter_context(patch.object(app.aiohttp, "ClientSession"))
            clock.monotonic.side_effect = [10.0, 12.0]
            get = Mock(side_effect=responses)
            client.return_value.__aenter__.return_value.get = get
            result = await app.download_all(
                photos, self.output, workers=2, max_retries=2,
                request_timeout=10, request_delay=0,
            )
            self.assertEqual(get.call_count, len(responses))
        text = log.getvalue()
        self.assertIn(f"Processed {len(photos)}/{len(photos)} files", text)
        return result, text

    async def test_skip_counts_one_file_without_transferring_existing_bytes(self):
        (self.output / "old.jpg").write_bytes(b"x" * 1000)
        (self.output / "unrelated.jpg").write_bytes(b"x" * 5000)
        photos = [
            {"name": "old.jpg", "originalUrl": "https://cdn.example/old", "size": 1000},
            {"name": "new.jpg", "originalUrl": "https://cdn.example/new", "size": 1000},
        ]
        result, text = await self.run_batch(photos, [FakeResponse(body=b"y" * 1000)])
        self.assertEqual(result, (2, 0))
        self.assertIn("Est. album size: 2.0 kB", text)
        self.assertIn("Received this run 1.0 kB", text)
        self.assertRegex(text, r"Average speed.*500(?:\.0)? bytes/s")

    async def test_retry_includes_partial_transfer_but_finishes_one_file(self):
        first = FakeResponse()
        first.content = FakeContent([b"x" * 600, ConnectionError("interrupted")])
        second = FakeResponse(body=b"y" * 1000)
        photos = [{"name": "new.jpg", "originalUrl": "https://cdn.example/new"}]
        result, text = await self.run_batch(photos, [first, second])
        self.assertEqual(result, (1, 0))
        self.assertIn("Est. album size: unknown", text)
        self.assertIn("Received this run 1.6 kB", text)
        self.assertRegex(text, r"Average speed.*800(?:\.0)? bytes/s")
        self.assertEqual((self.output / "new.jpg").read_bytes(), b"y" * 1000)
        self.assertFalse((self.output / "new.jpg.part").exists())

    async def test_mixed_sizes_and_failures_finish_file_progress(self):
        photos = [
            {"name": "missing.jpg", "size": 700},
            {"name": "gone.jpg", "originalUrl": "https://cdn.example/gone"},
            {"name": "small.jpg", "thumbnailUrl": "https://cdn.example/small", "size": "?"},
        ]
        result, text = await self.run_batch(
            photos, [FakeResponse(status=404), FakeResponse(body=b"a" * 250)]
        )
        self.assertEqual(result, (1, 2))
        self.assertIn("Est. album size: unknown", text)
        self.assertIn("Received this run 250 bytes", text)
        failures = json.loads((self.output / "failed-downloads.json").read_text("utf-8"))
        self.assertEqual([r["name"] for r in failures], ["missing.jpg", "gone.jpg"])

    async def test_failed_retries_keep_received_bytes_without_saving_a_file(self):
        response = FakeResponse()
        response.content = FakeContent([b"x" * 160, ConnectionError("interrupted")])
        photos = [{"name": "failed.jpg", "originalUrl": "https://cdn.example/failed"}]
        result, text = await self.run_batch(photos, [response, response])
        self.assertEqual(result, (0, 1))
        self.assertIn("Received this run 320 bytes", text)
        self.assertFalse((self.output / "failed.jpg").exists())
        self.assertFalse((self.output / "failed.jpg.part").exists())


if __name__ == "__main__":
    unittest.main()
