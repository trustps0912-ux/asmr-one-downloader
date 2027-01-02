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

    def test_status_applescript_declares_argv_handler(self):
        self.assertTrue(app.STATUS_APPLESCRIPT.lstrip().startswith("on run argv"))

    def test_cloud_status_query_retries_after_music_wake_and_then_succeeds(self):
        state = {
            "music_files": {},
            "music_status_query_error_since_epoch": 123,
        }
        with (
            patch.object(
                app,
                "query_cloud_statuses",
                side_effect=[RuntimeError("temporary Apple Events error"), {"PID-1": "uploaded"}],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as ensure,
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app.time, "sleep"),
        ):
            result = app.query_cloud_statuses_with_recovery(["PID-1"], state)

        self.assertEqual(result, {"PID-1": "uploaded"})
        self.assertEqual(query.call_count, 2)
        ensure.assert_called_once_with(relaunch=True, max_attempts=1)
        self.assertNotIn("music_status_query_error_since_epoch", state)

    def test_cloud_status_query_keeps_recovering_beyond_five_attempts(self):
        pending = self.make_file("pending.m4a", 5)
        pending_key = str(pending.resolve())
        state = {
            "works": {},
            "music_files": {
                pending_key: {
                    "persistent_id": "PID-PENDING",
                    "cloud_status": "uploading",
                    "local_removed": False,
                }
            },
        }
        expected = {"PID-PENDING": "unknown"}
        with (
            patch.object(
                app,
                "query_cloud_statuses",
                side_effect=[RuntimeError("AppleScript query failed")] * 7 + [expected],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as ensure,
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app.time, "sleep"),
        ):
            result = app.query_cloud_statuses_with_recovery(["PID-PENDING"], state)

        self.assertEqual(result, expected)
        self.assertEqual(query.call_count, 8)
        self.assertEqual(ensure.call_count, 7)
        self.assertEqual(
            ensure.call_args,
            unittest.mock.call(relaunch=True, max_attempts=1),
        )
        self.assertTrue(pending.is_file())
        self.assertFalse(state["music_files"][pending_key].get("local_removed"))
        self.assertFalse(state["music_files"][pending_key].get("manual_review_required"))

    def test_music_hidden_start_failure_falls_back_to_foreground(self):
        results = [
            subprocess.CompletedProcess(["open-hidden"], 1, "", "hidden launch failed"),
            subprocess.CompletedProcess(["open-foreground"], 0, "", ""),
        ]
        with (
            patch.object(app, "_music_process_running", return_value=False),
            patch.object(app.subprocess, "run", side_effect=results) as run,
            patch.object(app, "_wait_for_music_readiness") as readiness,
        ):
            app.ensure_apple_music_running()

        commands = [entry.args[0] for entry in run.call_args_list]
        self.assertEqual(commands[0], ["/usr/bin/open", "-g", "-j", "-a", "Music"])
        self.assertEqual(commands[1], ["/usr/bin/open", "-a", "Music"])
        readiness.assert_called_once_with(app.MUSIC_APP_START_TIMEOUT_SECONDS, "前台启动 Music.app")

    def test_music_readiness_failure_falls_back_to_foreground(self):
        results = [
            subprocess.CompletedProcess(["open-hidden"], 0, "", ""),
            subprocess.CompletedProcess(["open-foreground"], 0, "", ""),
        ]
        with (
            patch.object(app, "_music_process_running", return_value=False),
            patch.object(app.subprocess, "run", side_effect=results) as run,
            patch.object(
                app,
                "_wait_for_music_readiness",
                side_effect=[RuntimeError("Apple Events not responding"), None],
            ) as readiness,
        ):
            app.ensure_apple_music_running()

        commands = [entry.args[0] for entry in run.call_args_list]
        self.assertEqual(commands, [
            ["/usr/bin/open", "-g", "-j", "-a", "Music"],
            ["/usr/bin/open", "-a", "Music"],
        ])
        self.assertEqual(readiness.call_count, 2)

    def test_music_startup_stops_only_after_five_hidden_and_foreground_attempts(self):
        completed = subprocess.CompletedProcess(["open"], 0, "", "")
        with (
            patch.object(app, "_music_process_running", return_value=False),
            patch.object(app.subprocess, "run", return_value=completed) as run,
            patch.object(
                app,
                "_wait_for_music_readiness",
                side_effect=[RuntimeError("not ready")] * 10,
            ) as readiness,
            patch.object(app.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "连续 5 次"):
                app.ensure_apple_music_running()

        self.assertEqual(run.call_count, 10)
        self.assertEqual(readiness.call_count, 10)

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
        restart.assert_not_called()
        self.assertTrue(files[0].exists())
        self.assertFalse(files[1].exists())
        self.assertTrue(files[2].exists())

    def test_failed_normal_quit_aborts_without_forcing_process_termination(self):
        with (
            patch.object(app, "_music_process_running", return_value=True),
            patch.object(app, "wait_for_music_cloud_library_idle") as idle_check,
            patch.object(
                app,
                "quit_apple_music_normally",
                side_effect=RuntimeError("Music is busy；不会强制结束"),
            ) as quit_request,
        ):
            with self.assertRaisesRegex(RuntimeError, "不会强制结束"):
                app.restart_apple_music_after_batch()
        idle_check.assert_called_once_with()
        quit_request.assert_called_once_with()

    def test_upload_batch_does_not_expand_beyond_the_requested_track_set(self):
        requested = self.make_file("requested.m4a", 5)
        unrelated = self.make_file("not-in-this-batch.m4a", 5)
        state = {"works": {}, "music_files": {}}
        manifest = state["music_files"]
        imported = []

        def fake_import(batch, current_manifest, _state):
            imported.extend(batch)
            for path in batch:
                current_manifest[str(path.resolve())] = {
                    "persistent_id": path.stem,
                    "cloud_status": "uploading",
                    "local_removed": False,
                }

        def fake_wait(current_state, _asmrone):
            for path in imported:
                record = current_state["music_files"][str(path.resolve())]
                record["cloud_status"] = "uploaded"
                record["local_removed"] = True
                path.unlink()

        with (
            patch.object(app, "TARGET_EXPECTED", self.target),
            patch.object(app, "import_files_into_music", side_effect=fake_import),
            patch.object(app, "wait_until_uploaded_and_release", side_effect=fake_wait),
            patch.object(app, "list_local_audio_files", return_value=[requested, unrelated]),
            patch.object(app, "ensure_apple_music_running"),
            patch.object(app, "restart_apple_music_after_batch"),
        ):
            count, confirmed = app.import_and_release_upload_batches(
                [requested], manifest, state, "asmrone"
            )

        self.assertEqual(count, 1)
        self.assertTrue(confirmed)
        self.assertEqual(imported, [requested])
        self.assertFalse(requested.exists())
        self.assertTrue(unrelated.exists())


    def test_music_cloud_library_activity_script_scans_every_track_without_ui_automation(self):
        script = app.MUSIC_CLOUD_LIBRARY_ACTIVITY_APPLESCRIPT
        self.assertIn("every file track of library playlist 1", script)
        self.assertIn("set batchSize to 100", script)
        self.assertIn("cloud status of batchTracks", script)
        self.assertIn("if errorNumber is -1728 then", script)
        self.assertIn("cloud status of (item trackIndex of libraryTracks)", script)
        self.assertIn("not uploaded", script)
        self.assertIn("unknown", script)
        self.assertIn("converting", script)
        self.assertNotIn("System Events", script)
        self.assertNotIn("click ", script)

    def test_music_library_cloud_activity_parses_complete_snapshot(self):
        result = subprocess.CompletedProcess(
            ["osascript"], 0, "24447\t24447\t0\t0\t0\tfalse\n", ""
        )
        with patch.object(app.subprocess, "run", return_value=result) as run:
            activity = app.query_music_library_cloud_activity()

        self.assertEqual(
            activity,
            {
                "file_track_count": 24447,
                "cloud_status_count": 24447,
                "unknown_count": 0,
                "not_uploaded_count": 0,
                "unrecognized_count": 0,
                "converting": False,
            },
        )
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/osascript", "-e", app.MUSIC_CLOUD_LIBRARY_ACTIVITY_APPLESCRIPT],
        )

    def test_music_library_cloud_activity_rejects_incomplete_snapshot(self):
        result = subprocess.CompletedProcess(
            ["osascript"], 0, "24447\t24446\t0\t0\t0\tfalse\n", ""
        )
        with patch.object(app.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "数量不一致"):
                app.query_music_library_cloud_activity()

    def test_music_cloud_idle_requires_three_consecutive_clean_full_library_scans(self):
        samples = [
            {"file_track_count": 100, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 100, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 100, "unknown_count": 1, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 100, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 100, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 100, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
        ]
        with (
            patch.object(app, "query_music_library_cloud_activity", side_effect=samples) as query,
            patch.object(app.time, "sleep") as sleep,
        ):
            app.wait_for_music_cloud_library_idle()

        self.assertEqual(query.call_count, 6)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [app.MUSIC_CLOUD_IDLE_POLL_SECONDS] * 5,
        )

    def test_music_cloud_idle_resets_quiet_window_when_library_changes(self):
        samples = [
            {"file_track_count": 10, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 11, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 11, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
            {"file_track_count": 11, "unknown_count": 0, "not_uploaded_count": 0,
             "unrecognized_count": 0, "converting": False},
        ]
        with (
            patch.object(app, "query_music_library_cloud_activity", side_effect=samples) as query,
            patch.object(app.time, "sleep"),
        ):
            app.wait_for_music_cloud_library_idle()

        self.assertEqual(query.call_count, 4)

    def test_music_cloud_idle_blocks_on_unuploaded_unknown_or_converting(self):
        for field in ("unknown_count", "not_uploaded_count", "unrecognized_count"):
            sample = {
                "file_track_count": 10,
                "unknown_count": 0,
                "not_uploaded_count": 0,
                "unrecognized_count": 0,
                "converting": False,
            }
            sample[field] = 1
            with self.subTest(field=field):
                with (
                    patch.object(
                        app,
                        "query_music_library_cloud_activity",
                        side_effect=[sample] + [
                            {"file_track_count": 10, "unknown_count": 0,
                             "not_uploaded_count": 0, "unrecognized_count": 0,
                             "converting": False}
                        ] * (app.MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES),
                    ) as query,
                    patch.object(app.time, "sleep"),
                ):
                    app.wait_for_music_cloud_library_idle()
                self.assertGreaterEqual(query.call_count, app.MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES + 1)

        converting_sample = {
            "file_track_count": 10,
            "unknown_count": 0,
            "not_uploaded_count": 0,
            "unrecognized_count": 0,
            "converting": True,
        }
        with (
            patch.object(
                app,
                "query_music_library_cloud_activity",
                side_effect=[converting_sample] + [
                    {"file_track_count": 10, "unknown_count": 0,
                     "not_uploaded_count": 0, "unrecognized_count": 0,
                     "converting": False}
                ] * app.MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES,
            ) as query,
            patch.object(app.time, "sleep"),
        ):
            app.wait_for_music_cloud_library_idle()
        self.assertGreaterEqual(query.call_count, app.MUSIC_CLOUD_IDLE_REQUIRED_SAMPLES + 1)

    def test_music_restart_does_not_quit_when_full_library_check_fails(self):
        with (
            patch.object(app, "_music_process_running", return_value=True),
            patch.object(
                app,
                "wait_for_music_cloud_library_idle",
                side_effect=RuntimeError("full library status unavailable"),
            ),
            patch.object(app, "quit_apple_music_normally") as quit_request,
        ):
            with self.assertRaisesRegex(RuntimeError, "full library status unavailable"):
                app.restart_apple_music_after_batch()
        quit_request.assert_not_called()

    def test_music_restart_checks_full_library_before_normal_quit(self):
        with (
            patch.object(app, "_music_process_running", return_value=True),
            patch.object(app, "wait_for_music_cloud_library_idle") as idle_check,
            patch.object(app, "quit_apple_music_normally") as quit_request,
        ):
            app.restart_apple_music_after_batch()
        idle_check.assert_called_once_with()
        quit_request.assert_called_once_with()


    def test_music_quit_uses_only_normal_apple_event_after_idle_gate(self):
        completed = subprocess.CompletedProcess(
            ["/usr/bin/osascript"], 0, "", ""
        )
        with (
            patch.object(app.subprocess, "run", return_value=completed) as run,
            patch.object(app, "_wait_for_music_process") as wait_for_exit,
        ):
            app.quit_apple_music_normally()

        run.assert_called_once_with(
            ["/usr/bin/osascript", "-e", 'tell application "Music" to quit'],
            text=True,
            capture_output=True,
            timeout=app.MUSIC_APP_QUIT_TIMEOUT_SECONDS,
        )
        wait_for_exit.assert_called_once_with(
            False, app.MUSIC_APP_QUIT_TIMEOUT_SECONDS, "退出 Music.app"
        )

    def test_music_quit_timeout_leaves_music_running_and_does_not_force_kill(self):
        with (
            patch.object(
                app.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["osascript"], app.MUSIC_APP_QUIT_TIMEOUT_SECONDS),
            ),
            patch.object(app, "_music_process_running", return_value=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "不会强制结束进程"):
                app.quit_apple_music_normally()


if __name__ == "__main__":
    unittest.main()
