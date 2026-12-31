from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class SmallMusicUploadBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "Music" / "asmr"
        self.work = self.target / "RJ123456"
        self.work.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def make_file(self, name: str, size: int) -> Path:
        path = self.work / name
        with path.open("wb") as handle:
            handle.truncate(size)
        return path

    def test_batch_obeys_track_count_limit(self):
        files = [self.make_file(f"{index:02}.m4a", 10) for index in range(4)]
        selected = app.select_upload_batch(files, max_tracks=2, max_bytes=1000)
        self.assertEqual(selected, files[:2])

    def test_batch_stops_before_exceeding_byte_limit(self):
        files = [
            self.make_file("01.m4a", 60),
            self.make_file("02.m4a", 40),
            self.make_file("03.m4a", 1),
        ]
        self.assertEqual(
            app.select_upload_batch(files, max_tracks=10, max_bytes=100),
            files[:2],
        )

    def test_single_track_over_batch_target_runs_alone(self):
        large = self.make_file("large.m4a", 101)
        next_file = self.make_file("next.m4a", 1)
        self.assertEqual(
            app.select_upload_batch([large, next_file], max_tracks=10, max_bytes=100),
            [large],
        )

    def test_zero_sized_track_is_rejected(self):
        empty = self.make_file("empty.m4a", 0)
        with self.assertRaisesRegex(RuntimeError, "音轨为空"):
            app.select_upload_batch([empty])

    def test_import_release_cycle_uses_small_chunks_and_restarts_between_them(self):
        files = [self.make_file(f"{index:02}.m4a", 5) for index in range(3)]
        state = {"works": {}, "music_files": {}}
        manifest = state["music_files"]
        import_sizes = []

        def fake_import(batch, current_manifest, current_state):
            import_sizes.append(len(batch))
            for path in batch:
                current_manifest[str(path.resolve())] = {
                    "persistent_id": path.stem,
                    "cloud_status": "uploading",
                    "local_removed": False,
                }

        def fake_wait(current_state, _asmrone):
            current_manifest = current_state["music_files"]
            for path_text, record in current_manifest.items():
                path = Path(path_text)
                if not record.get("local_removed"):
                    # Simulate the existing Uploaded/Matched gate removing only
                    # the files whose cloud status has become confirmed.
                    record["cloud_status"] = "uploaded"
                    path.unlink()
                    record["local_removed"] = True

        with (
            patch.object(app, "TARGET_EXPECTED", self.target),
            patch.object(app, "import_files_into_music", side_effect=fake_import),
            patch.object(app, "wait_until_uploaded_and_release", side_effect=fake_wait),
            patch.object(app, "ensure_apple_music_running") as ensure,
            patch.object(app, "restart_apple_music_after_batch") as restart,
        ):
            count, all_confirmed = app.import_and_release_upload_batches(
                files, manifest, state, "asmrone", max_tracks=2, max_bytes=100
            )

        self.assertTrue(all_confirmed)
        self.assertEqual(count, 2)
        self.assertEqual(import_sizes, [2, 1])
        self.assertEqual(ensure.call_count, 2)
        self.assertEqual(restart.call_count, 2)
        self.assertTrue(all(not path.exists() for path in files))

    def test_unknown_track_does_not_count_as_batch_complete(self):
        path = self.make_file("unknown.m4a", 5)
        key = str(path.resolve())
        manifest = {
            key: {
                "persistent_id": "PID-UNKNOWN",
                "cloud_status": "unknown",
                "local_removed": False,
                "manual_review_required": True,
            }
        }
        with patch.object(app, "TARGET_EXPECTED", self.target), patch.object(
            app, "DOWNLOADS_EXPECTED", self.root / "Downloads"
        ):
            self.assertFalse(app.batch_track_confirmed_and_released(path, manifest))
        self.assertTrue(path.exists())

    def test_uploaded_track_counts_only_after_local_release(self):
        path = self.make_file("uploaded.m4a", 5)
        key = str(path.resolve())
        manifest = {
            key: {
                "persistent_id": "PID-UPLOADED",
                "cloud_status": "uploaded",
                "local_removed": True,
            }
        }
        path.unlink()
        with patch.object(app, "TARGET_EXPECTED", self.target):
            self.assertTrue(app.batch_track_confirmed_and_released(path, manifest))

    def test_successful_error_retry_chain_counts_as_confirmed(self):
        original = self.make_file("original.m4a", 5)
        retry = self.make_file("original [retry].m4a", 5)
        original_key = str(original.resolve())
        retry_key = str(retry.resolve())
        original_manifest_path = self.root / "Downloads" / "RJ123456" / original.name
        retry_manifest_path = self.root / "Downloads" / "RJ123456" / retry.name
        original_manifest_path.parent.mkdir(parents=True)
        original.rename(original_manifest_path)
        retry.rename(retry_manifest_path)
        retry_manifest_key = str(retry_manifest_path)
        original_manifest_key = str(original_manifest_path)
        retry_manifest = {
            original_manifest_key: {
                "cloud_status": "removed-for-cloud-error-retry",
                "local_removed": True,
                "superseded_by_retry_path": retry_manifest_key,
            },
            retry_manifest_key: {
                "persistent_id": "PID-RETRY",
                "cloud_status": "matched",
                "local_removed": True,
            },
        }
        retry_manifest_path.unlink()
        with (
            patch.object(app, "TARGET_EXPECTED", self.target),
            patch.object(app, "DOWNLOADS_EXPECTED", self.root / "Downloads"),
        ):
            self.assertTrue(
                app.batch_track_confirmed_and_released(original, retry_manifest)
            )

    def test_music_restart_uses_normal_quit_and_open_without_force_kill(self):
        results = [
            subprocess.CompletedProcess(["pgrep"], 0, "123\n", ""),
            subprocess.CompletedProcess(["osascript"], 0, "", ""),
            subprocess.CompletedProcess(["pgrep"], 1, "", ""),
            subprocess.CompletedProcess(["pgrep"], 1, "", ""),
            subprocess.CompletedProcess(["open"], 0, "", ""),
            subprocess.CompletedProcess(["pgrep"], 0, "456\n", ""),
            subprocess.CompletedProcess(["osascript"], 0, "Library\t128\n", ""),
        ]
        with (
            patch.object(app.subprocess, "run", side_effect=results) as run,
            patch.object(app.time, "sleep"),
        ):
            app.restart_apple_music_after_batch()
            app.ensure_apple_music_running()

        commands = [entry.args[0] for entry in run.call_args_list]
        self.assertIn(
            ["/usr/bin/osascript", "-e", 'tell application "Music" to quit'],
            commands,
        )
        self.assertIn(["/usr/bin/open", "-g", "-j", "-a", "Music"], commands)
        self.assertIn(
            ["/usr/bin/osascript", "-e", app.MUSIC_APP_READINESS_APPLESCRIPT],
            commands,
        )
        self.assertFalse(any(command[0].endswith("/kill") for command in commands))
        self.assertFalse(any("killall" in command for command in commands))

    def test_music_readiness_retries_until_library_responds(self):
        results = [
            subprocess.CompletedProcess(["pgrep"], 0, "123\n", ""),
            subprocess.CompletedProcess(["pgrep"], 0, "123\n", ""),
            subprocess.CompletedProcess(["osascript"], 1, "", "Music is still initializing"),
            subprocess.CompletedProcess(["pgrep"], 0, "123\n", ""),
            subprocess.CompletedProcess(["osascript"], 0, "Library\t42\n", ""),
        ]
        with (
            patch.object(app.subprocess, "run", side_effect=results) as run,
            patch.object(app.time, "sleep"),
        ):
            app.ensure_apple_music_running()

        readiness_calls = [
            entry.args[0]
            for entry in run.call_args_list
            if entry.args[0][:2] == ["/usr/bin/osascript", "-e"]
        ]
        self.assertEqual(len(readiness_calls), 2)
        self.assertEqual(
            readiness_calls[-1],
            ["/usr/bin/osascript", "-e", app.MUSIC_APP_READINESS_APPLESCRIPT],
        )

    def test_music_not_ready_blocks_import_and_preserves_audio(self):
        path = self.make_file("not-ready.m4a", 5)
        state = {"works": {}, "music_files": {}}
        with (
            patch.object(
                app,
                "ensure_apple_music_running",
                side_effect=RuntimeError("Apple Music 未进入就绪状态"),
            ),
            patch.object(app, "import_files_into_music") as import_files,
        ):
            with self.assertRaisesRegex(RuntimeError, "未进入就绪状态"):
                app.import_and_release_upload_batches(
                    [path], state["music_files"], state, "asmrone"
                )

        import_files.assert_not_called()
        self.assertTrue(path.is_file())

    def test_unconfirmed_batch_stops_before_importing_next_batch(self):
        files = [self.make_file(f"{index:02}.m4a", 5) for index in range(3)]
        state = {"works": {}, "music_files": {}}
        manifest = state["music_files"]
        import_sizes = []

        def fake_import(batch, current_manifest, current_state):
            import_sizes.append(len(batch))
            for path in batch:
                current_manifest[str(path.resolve())] = {
                    "persistent_id": path.stem,
                    "cloud_status": "uploading",
                    "local_removed": False,
                }

        def fake_wait(current_state, _asmrone):
            current_manifest = current_state["music_files"]
            for path_text, record in current_manifest.items():
                path = Path(path_text)
                if path.name == "00.m4a":
                    record["cloud_status"] = "unknown"
                    record["manual_review_required"] = True
                elif not record.get("local_removed"):
                    record["cloud_status"] = "uploaded"
                    record["local_removed"] = True
                    path.unlink()

        with (
            patch.object(app, "TARGET_EXPECTED", self.target),
            patch.object(app, "import_files_into_music", side_effect=fake_import),
            patch.object(app, "wait_until_uploaded_and_release", side_effect=fake_wait),
            patch.object(app, "ensure_apple_music_running") as ensure,
            patch.object(app, "restart_apple_music_after_batch") as restart,
        ):
            count, all_confirmed = app.import_and_release_upload_batches(
                files, manifest, state, "asmrone", max_tracks=2, max_bytes=100
            )

        self.assertEqual(count, 1)
        self.assertFalse(all_confirmed)
        self.assertEqual(import_sizes, [2])
        ensure.assert_called_once()
        restart.assert_called_once()
        self.assertTrue(files[0].exists())
        self.assertFalse(files[1].exists())
        self.assertTrue(files[2].exists())

    def test_failed_normal_quit_aborts_without_forcing_process_termination(self):
        results = [
            subprocess.CompletedProcess(["pgrep"], 0, "123\n", ""),
            subprocess.CompletedProcess(["osascript"], 1, "", "Music is busy"),
        ]
        with patch.object(app.subprocess, "run", side_effect=results) as run:
            with self.assertRaisesRegex(RuntimeError, "不会强制结束"):
                app.restart_apple_music_after_batch()
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
