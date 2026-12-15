import asyncio
import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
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
            if isinstance(chunk, BaseException):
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

    def get(self, _url, timeout=None, allow_redirects=True):
        self.calls += 1
        self.allow_redirects = allow_redirects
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

    def test_album_id_has_a_whole_path_segment_or_query_field(self):
        domain = "https://m.alltuu.com"
        for field in ("shortName", "albumId"):
            self.assertEqual(app.parse_alltuu_url(f"{domain}/?{field}={ALBUM_ID}"), ALBUM_ID)
        for suffix in (f"/album/{ALBUM_ID}5", f"/?albumId={ALBUM_ID}x", f"/?otheralbumId={ALBUM_ID}"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                app.parse_alltuu_url(domain + suffix)

    def test_malformed_photo_url_does_not_hide_valid_fallback(self):
        self.assertEqual(app.select_photo_url({
            "originalUrl": "https:///missing", "bigUrl": "https://cdn.example/file",
        }), "https://cdn.example/file")

    def test_non_finite_delays_are_invalid(self):
        for value in ("inf", "nan", "-0.1"):
            with self.subTest(value=value), self.assertRaises(app.argparse.ArgumentTypeError):
                app.nonnegative_float(value)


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

    def test_collisions_with_generated_suffixes_and_internal_filenames(self):
        photos = [
            {"name": "same_1.jpg"}, {"name": "same_1_000003.jpg"},
            {"name": "same.jpg", "id": 1}, {"name": "SAME.jpg", "id": 1},
            {"name": "failed-downloads.json"}, {"name": "IMG.jpg.part"},
            {"name": "COM1.photo.jpg"}, {"name": "花" * 148 + ".jpg"},
            {"name": "a." + "b" * 280},
        ]
        names = [name.casefold() for _, name in app.prepare_download_items(photos)]
        self.assertEqual(len(set(names)), len(photos))
        self.assertNotIn(app.FAILURE_FILENAME, names)
        self.assertTrue(names[6].startswith("_com1."))
        for name in names:
            self.assertFalse(name.endswith(".part"))
            self.assertLessEqual(len(name.encode("utf-8")), 240)

    def test_failed_report_write_preserves_previous_report_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            manifest = app.save_failures(path, [app.failure("old.jpg", "missing")])
            previous = manifest.read_bytes()
            with patch.object(Path, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    app.save_failures(path, [app.failure("new.jpg", "missing")])
            self.assertEqual(manifest.read_bytes(), previous)
            self.assertEqual(list(path.iterdir()), [manifest])
            app.save_failures(path, [], clear_previous=False)
            self.assertEqual(manifest.read_bytes(), previous)
            app.save_failures(path, [])
            self.assertFalse(manifest.exists())

    def test_unrelated_file_at_manifest_path_survives_failure_and_success(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            report = path / app.FAILURE_FILENAME
            report.write_bytes(b"keep this")
            with self.assertRaises(ValueError):
                app.save_failures(path, [app.failure("photo.jpg", "missing")])
            app.save_failures(path, [])
            self.assertEqual(report.read_bytes(), b"keep this")


class RetryTests(unittest.TestCase):
    def test_retry_after_seconds(self):
        self.assertEqual(app.retry_after_seconds("3"), 3.0)
        self.assertIsNone(app.retry_after_seconds("not-a-date"))
        self.assertIsNone(app.retry_after_seconds("nan"))
        self.assertIsNone(app.retry_after_seconds("inf"))
        with patch.object(app, "time") as clock:
            clock.time.return_value = 10
            self.assertEqual(app.retry_after_seconds("Thu, 01 Jan 1970 00:00:13 GMT"), 3.0)


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, path, session, attempts=1):
        return await app.download_single(
            session, {"originalUrl": "https://cdn.example/image.jpg"},
            "image.jpg", path, DummyProgress(), 1, asyncio.Semaphore(1),
            attempts, 10, 0,
        )

    async def test_small_existing_target_and_foreign_part_are_never_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            session = FakeSession(FakeResponse(body=b"x" * 200))
            target = output / "image.jpg"
            part = output / "image.jpg.part"
            target.write_bytes(b"old")
            part.write_bytes(b"unrelated")
            self.assertEqual((await self.request(output, session))["status"], "failed")
            self.assertEqual(session.calls, 0)
            self.assertEqual(target.read_bytes(), b"old")
            target.unlink()
            self.assertEqual((await self.request(output, session))["status"], "downloaded")
            self.assertEqual(part.read_bytes(), b"unrelated")
            self.assertFalse(session.allow_redirects)

    async def test_cancel_after_one_chunk_cleans_only_owned_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            part = output / "image.jpg.part"
            part.write_bytes(b"unrelated")
            response = FakeResponse()
            response.content = FakeContent([b"x" * 200, asyncio.CancelledError()])
            with self.assertRaises(asyncio.CancelledError):
                await self.request(output, FakeSession(response))
            self.assertEqual(list(output.iterdir()), [part])
            self.assertEqual(part.read_bytes(), b"unrelated")

    async def test_no_clobber_when_target_appears_during_transfer(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            target = output / "image.jpg"

            async def chunks(_size):
                target.write_bytes(b"another process")
                yield b"x" * 200

            response = FakeResponse()
            response.content.iter_chunked = chunks
            self.assertEqual((await self.request(output, FakeSession(response)))["status"], "failed")
            self.assertEqual(target.read_bytes(), b"another process")
            self.assertEqual(list(output.iterdir()), [target])

    async def test_bad_payload_cannot_be_published(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for response in (
                FakeResponse(body=b"x" * 100),
                FakeResponse(body=b"x" * 200, headers={"Content-Type": "text/html"}),
                FakeResponse(body=b"x" * 200, headers={"Content-Length": "300"}),
            ):
                with self.subTest(response=response):
                    self.assertEqual((await self.request(output, FakeSession(response)))["status"], "failed")
                    self.assertEqual(list(output.iterdir()), [])

    async def test_transient_response_retries_but_permanent_error_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for status, headers, calls in (
                (429, {"Retry-After": "2"}, 2),
                (503, {"Retry-After": "90"}, 1),
                (403, {}, 1), (302, {}, 1), (400, {}, 1),
            ):
                session = FakeSession(FakeResponse(status=status, headers=headers))
                with self.subTest(status=status), patch.object(asyncio, "sleep") as sleep:
                    result = await self.request(output, session, attempts=2)
                    self.assertIn(str(status), result["error"])
                    self.assertEqual(session.calls, calls)
                    if calls == 2:
                        sleep.assert_awaited_once_with(2.0)
                    else:
                        sleep.assert_not_awaited()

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
        response.content = FakeContent([b"x" * 160, ConnectionError("https://cdn.example/private")])
        photos = [{"name": "failed.jpg", "originalUrl": "https://cdn.example/failed"}]
        result, text = await self.run_batch(photos, [response, response])
        self.assertEqual(result, (0, 1))
        self.assertIn("Received this run 320 bytes", text)
        self.assertFalse((self.output / "failed.jpg").exists())
        self.assertFalse((self.output / "failed.jpg.part").exists())
        report = (self.output / app.FAILURE_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("https://", report)
        self.assertIn("ConnectionError", report)


class BrowserFixtureTests(unittest.TestCase):
    """Check the Python control flow without starting Edge or executing page scripts."""

    def extract(self, scripts):
        log = io.StringIO()
        driver = Mock()
        driver.execute_script.side_effect = scripts
        modules = {
            "selenium": SimpleNamespace(webdriver=SimpleNamespace(Edge=Mock(return_value=driver))),
            "selenium.webdriver.edge.options": SimpleNamespace(Options=Mock()),
            "selenium.webdriver.support.ui": SimpleNamespace(WebDriverWait=Mock()),
        }
        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, modules))
            stack.enter_context(patch.object(app, "console", app.Console(file=log)))
            stack.enter_context(patch.object(app.time, "sleep"))
            result = app.extract_photos(ALBUM_ID, "https://m.alltuu.com/album/" + ALBUM_ID)
        driver.quit.assert_called_once_with()
        return result, log.getvalue()

    def test_fallback_handles_literal_markup_in_title(self):
        result, log = self.extract([
            "[/red] demo", None, 0, {"segments": {}},
            {"total": 1, "steps": 1, "mode": "container"}, [{"name": "photo.jpg"}],
        ])
        self.assertEqual(result["photos"], [{"name": "photo.jpg"}])
        self.assertIn("[/red] demo", log)

    def test_failed_segment_is_not_reported_as_a_complete_batch(self):
        result, _ = self.extract([
            "Demo", None, 0,
            {"segments": {"1": {"t": "2"}}, "defaultSeg": 1, "origClassify": {"id": 1}},
            0, {"error": "No container"}, [{"name": "one.jpg"}],
        ])
        self.assertEqual(result["total_expected"], 2)
        self.assertTrue(result["extraction_errors"])

    def test_browser_error_text_is_not_echoed(self):
        result, log = self.extract([RuntimeError("https://cdn.example/private")])
        self.assertEqual(result["photos"], [])
        self.assertNotIn("cdn.example", log)
        self.assertIn("RuntimeError", log)


class CommandLineTests(unittest.TestCase):
    def run_cli(self, result, extraction_error=None):
        output = io.StringIO()
        with ExitStack() as stack:
            base = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(patch.object(app, "console", app.Console(file=output)))
            stack.enter_context(patch.object(
                app, "extract_photos", return_value=result, side_effect=extraction_error,
            ))
            http = stack.enter_context(patch.object(app.aiohttp, "ClientSession"))
            stack.enter_context(patch.object(app.aiohttp, "TCPConnector"))
            http.return_value.__aenter__.return_value.get = Mock(return_value=FakeResponse(body=b"x" * 200))
            code = app.main([ALBUM_ID, "-o", base, "--request-delay", "0"])
            reports = list(Path(base).glob("*/failed-downloads.json"))
            failures = json.loads(reports[0].read_text("utf-8")) if reports else []
            return code, output.getvalue(), failures

    def test_missing_and_valid_urls_both_reach_batch(self):
        result = {"title": "[Demo]", "photos": [
            {"name": "good.jpg", "url1920": "https://cdn.example/good"},
            {"name": "missing.jpg"},
        ]}
        code, text, failures = self.run_cli(result)
        self.assertEqual(code, 1)
        self.assertIn("1 downloaded or already present", text)
        self.assertIn("1920: 1", text)
        self.assertEqual([r["name"] for r in failures], ["missing.jpg"])

    def test_exit_codes_for_empty_album_unavailable_url_and_interrupt(self):
        self.assertEqual(self.run_cli({"photos": []})[0], 1)
        self.assertEqual(self.run_cli({"photos": [{}]})[0], 1)
        self.assertEqual(self.run_cli(None, KeyboardInterrupt)[0], 130)

    def test_malformed_records_appear_in_manifest_without_urls(self):
        code, text, failures = self.run_cli({"photos": [
            None, {"name": "https://cdn.example/private"}, {"name": "file.jpg"},
        ]})
        self.assertEqual(code, 1)
        self.assertEqual(len(failures), 3)
        self.assertNotIn("cdn.example", json.dumps(failures) + text)

    def test_output_error_returns_failure(self):
        with patch.object(app, "resolve_output_directory", side_effect=PermissionError):
            code, text, _ = self.run_cli({"photos": [{}]})
        self.assertEqual(code, 1)
        self.assertIn("PermissionError", text)

    def test_successful_download_with_and_without_segment_errors(self):
        album = {"photos": [{"originalUrl": "https://cdn.example/demo"}]}
        self.assertEqual(self.run_cli(album)[0], 0)
        self.assertEqual(self.run_cli(dict(album, extraction_errors=True))[0], 1)


if __name__ == "__main__":
    unittest.main()
